"""Actual producer/catalog/packet integration, without provider or target code."""

import ast
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import kimi_scout as scout
import kimi_scout_research as research


def blob(raw):
    data=raw.encode()
    return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()


class Context:
    def __init__(self):
        self.commit='a'*40
        self.raw={
            'pkg/__init__.py':'',
            'pkg/domain/helper.py':'def convert(x):\n    return x + 1\n',
            'pkg/domain/layer.py':'from .helper import convert as quantize\ndef apply(x):\n    return quantize(x)\n',
            'tests/test_layer.py':'from pkg.domain.layer import apply\ndef test_result():\n    assert apply(1) == 2\n',
        }
        self.cached=set()
        self.calls=[]
        self.queries=[]

    def snapshot(self,repo,ref='main'):
        return {'commit':self.commit,'files':list(self.raw),'blobs':{p:blob(t) for p,t in self.raw.items()}}

    def cached_source_text(self,repo,commit,path):
        return self.raw[path] if path in self.cached else None

    def source(self,repo,commit,path,*,request_hints='',max_lines=20,module_scope=False):
        self.calls.append((path,request_hints))
        self.cached.add(path)
        lines=self.raw[path].splitlines()
        result={'url':f'https://raw.githubusercontent.com/{repo}/{commit}/{path}',
                'text':'\n'.join(f'{i+1}: {s}' for i,s in enumerate(lines[:max_lines]))}
        if request_hints:
            name=request_hints.removeprefix('definition(').removesuffix(')')
            node=next(n for n in ast.parse(self.raw[path]).body if isinstance(n,ast.FunctionDef) and n.name==name)
            start=min([node.lineno]+[d.lineno for d in node.decorator_list])
            result.update(text='\n'.join(f'{i+1}: {lines[i]}' for i in range(start-1,node.end_lineno)),
                          requested_definition={'name':name,'start_line':start,'end_line':node.end_lineno},
                          requested_definition_complete=True)
        return result

    def duplicate_sources(self,repo,title):
        self.queries.append(title)
        return []


class ImportIntakeTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        scout.initialize(self.root)
        self.spec={'repo':'owner/project','source_prefixes':['pkg/domain/'],
            'question':'Inspect a supported caller, preserve intentional rejection.',
            'import_contract_intake':{'test_prefixes':['tests/'],'package_roots':{'pkg':'pkg'}}}
        self.path=self.root/'config.json'
        self.path.write_text(json.dumps({'objective':'Useful evidence','queue_target':4,'repos':[self.spec]}),encoding='utf-8')
        self.context=Context()
        self.producer=research.ResearchProducer(self.root,self.path,context=self.context)

    def jobs(self):
        with scout.connect(self.root) as db:
            return list(db.execute('SELECT packet FROM jobs ORDER BY created'))

    def test_discovers_direct_test_case_with_visible_imports_and_complete_sources(self):
        progress={}
        self.assertTrue(self.producer.import_contract_audit(self.spec,progress))
        packet=json.loads(self.jobs()[0]['packet'])
        self.assertEqual(progress['import_contracts']['directly_test_linked_cases'],1)
        self.assertEqual(progress['import_contracts']['source_files_available'],3)
        self.assertEqual(self.context.queries,['apply'])
        imports=[s for s in packet['sources'] if s.get('noncontiguous_import_excerpt')]
        self.assertEqual(len(imports),2)
        self.assertTrue(any('convert as quantize' in s['text'] for s in imports))
        self.assertTrue(all(s['requested_definition_complete'] for s in packet['sources'] if s.get('requested_definition')))

    def test_unchanged_snapshot_or_unrelated_commit_does_not_buy_repeat_work(self):
        progress={}
        self.assertTrue(self.producer.import_contract_audit(self.spec,progress))
        self.assertFalse(self.producer.import_contract_audit(self.spec,progress))
        self.context.commit='b'*40
        self.assertFalse(self.producer.import_contract_audit(self.spec,progress))
        self.assertEqual(len(self.jobs()),1)

    def test_imported_function_with_same_name_method_reaches_real_source_reader(self):
        from kimi_scout_context import PublicContext

        self.context.raw['pkg/domain/helper.py'] += (
            'class Adapter:\n    def convert(self, x):\n        return x - 1\n'
        )
        reader = PublicContext(self.root)
        reader.source_body = lambda repo, commit, path: (
            f'https://raw.githubusercontent.com/{repo}/{commit}/{path}',
            self.context.raw[path],
        )

        def source(repo, commit, path, **kwargs):
            self.context.cached.add(path)
            return reader.source(repo, commit, path, **kwargs)

        self.context.source = source
        ordinary = source('owner/project', self.context.commit, 'pkg/domain/helper.py',
                          request_hints='definition(convert)')
        self.assertNotIn('requested_definition', ordinary)
        progress = {}
        self.assertTrue(self.producer.import_contract_audit(self.spec, progress))
        packet = json.loads(self.jobs()[0]['packet'])
        selected = next(s for s in packet['sources']
                        if s.get('requested_definition', {}).get('name') == 'convert')
        self.assertTrue(selected['requested_definition_complete'])
        self.assertEqual(selected['requested_definition']['scope'], 'module')
        self.assertEqual(selected['text'], '1: def convert(x):\n2:     return x + 1')
        self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
        self.assertEqual(len(self.jobs()), 1)

    def test_changed_selected_dependency_can_reopen_a_real_new_body(self):
        progress={}
        self.assertTrue(self.producer.import_contract_audit(self.spec,progress))
        self.context.raw['pkg/domain/helper.py']='def convert(x):\n    return x + 2\n'
        self.context.commit='b'*40
        self.assertTrue(self.producer.import_contract_audit(self.spec,progress))
        self.assertEqual(len(self.jobs()),2)

    def test_old_unresolved_module_scope_is_retried_once_without_guessing(self):
        original = self.context.source
        attempts = []

        def unresolved(repo, commit, path, **kwargs):
            result = original(repo, commit, path, **kwargs)
            if path.endswith('/helper.py') and kwargs.get('request_hints'):
                attempts.append(path)
                result.pop('requested_definition', None)
            return result

        self.context.source = unresolved
        progress = {}
        self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
        waits = progress['import_contract_waits']['contract_case_waits']
        prior = next(iter(waits.values()))
        prior.pop('module_scope', None)
        before = len(attempts)
        self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
        self.assertEqual(len(attempts), before + 1)
        self.assertTrue(next(iter(waits.values()))['module_scope'])
        self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
        self.assertEqual(len(attempts), before + 1)
        self.assertEqual(self.jobs(), [])

    def test_seen_contract_does_not_retry_for_module_scope_migration(self):
        progress = {}
        self.assertTrue(self.producer.import_contract_audit(self.spec, progress))
        case = self.producer.import_catalogs[self.spec['repo']]['cases'][0]
        identity = hashlib.sha256(scout.dumps(research.selection_identity(
            case, self.context.snapshot(self.spec['repo']))).encode()).hexdigest()
        for reason in ['definition_unresolved', 'incomplete_contract_packet']:
            progress['import_contract_waits']['contract_case_waits'][case['id']] = {
                'reason': reason, 'identity': identity,
            }
            calls = len(self.context.calls)
            self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
            self.assertEqual(len(self.context.calls), calls)
        self.assertEqual(len(self.jobs()), 1)

    def test_old_packing_wait_retries_with_complete_sources(self):
        progress = {}
        with patch.object(self.producer, 'contract_audit', return_value=False):
            self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
        case = self.producer.import_catalogs[self.spec['repo']]['cases'][0]
        identity = hashlib.sha256(scout.dumps(research.selection_identity(
            case, self.context.snapshot(self.spec['repo']))).encode()).hexdigest()
        waits = progress.setdefault('import_contract_waits', {}).setdefault(
            'contract_case_waits', {})
        waits[case['id']] = {'reason': 'incomplete_contract_packet', 'identity': identity,
                             'detail': 'required definition was displaced by packet packing'}
        self.assertTrue(self.producer.import_contract_audit(self.spec, progress))
        packet = json.loads(self.jobs()[0]['packet'])
        definitions = [s for s in packet['sources'] if s.get('requested_definition')]
        self.assertEqual(len(definitions), 3)
        self.assertTrue(all(s['requested_definition_complete'] for s in definitions))
        self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
        self.assertEqual(len(self.jobs()), 1)

    def test_unfittable_old_wait_retries_once_and_keeps_the_budget_guard(self):
        progress = {}
        with patch.object(scout, 'MAX_INPUT_BYTES', len(scout.build_prompt('').encode()) + 100):
            self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
            waits = progress['import_contract_waits']['contract_case_waits']
            prior = next(iter(waits.values()))
            self.assertEqual(prior['reason'], 'incomplete_contract_packet')
            prior.pop('module_scope', None)
            calls = len(self.context.calls)
            self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
            self.assertGreater(len(self.context.calls), calls)
            calls = len(self.context.calls)
            self.assertTrue(next(iter(waits.values()))['module_scope'])
            self.assertFalse(self.producer.import_contract_audit(self.spec, progress))
            self.assertEqual(len(self.context.calls), calls)
        self.assertEqual(self.jobs(), [])

    def test_helper_only_test_does_not_enter_automatic_intake(self):
        self.context.raw['tests/test_layer.py']='from pkg.domain.helper import convert\ndef test_helper():\n    assert convert(1) == 2\n'
        progress={}
        self.assertFalse(self.producer.import_contract_audit(self.spec,progress))
        self.assertEqual(progress['import_contracts']['draft_count'],1)
        self.assertEqual(progress['import_contracts']['directly_test_linked_cases'],0)
        self.assertEqual(self.jobs(),[])

    def test_manual_case_waits_are_not_erased_by_generated_cases(self):
        progress={'contract_case_waits':{'owner-selected':{'reason':'source_absent'}}}
        self.assertTrue(self.producer.import_contract_audit(self.spec,progress))
        self.assertIn('owner-selected',progress['contract_case_waits'])
        self.assertIn('import_contract_waits',progress)

    def test_bounded_prefetch_continues_when_the_first_batch_has_no_linked_test(self):
        self.context.raw['tests/zz_actual.py']=self.context.raw.pop('tests/test_layer.py')
        for i in range(10):
            self.context.raw[f'tests/filler_{i}.py']='def test_unrelated():\n    assert True\n'
        progress={}
        before=research.refill_cursor(progress)
        self.assertFalse(self.producer.import_contract_audit(self.spec,progress))
        self.assertEqual(progress['import_contracts']['source_files_available'],8)
        self.assertNotEqual(research.refill_cursor(progress),before)
        self.assertEqual(sum(not hints for _,hints in self.context.calls),8)
        self.assertTrue(self.producer.import_contract_audit(self.spec,progress))
        self.assertEqual(len(self.jobs()),1)

    def test_known_unavailable_source_is_not_retried_until_its_blob_changes(self):
        self.context.raw['pkg/domain/unsupported.py']='def unavailable():\n    pass\n'
        original=self.context.source
        attempts=[]
        def source(repo,commit,path,**kwargs):
            if path.endswith('/unsupported.py'):
                attempts.append(path)
                raise ValueError('binary source is not supported')
            return original(repo,commit,path,**kwargs)
        self.context.source=source
        progress={}
        self.assertTrue(self.producer.import_contract_audit(self.spec,progress))
        self.context.commit='b'*40
        self.assertFalse(self.producer.import_contract_audit(self.spec,progress))
        self.assertEqual(len(attempts),1)

    def test_default_off_and_explicit_paths_are_validated(self):
        absent={k:v for k,v in self.spec.items() if k!='import_contract_intake'}
        self.assertFalse(self.producer.import_contract_audit(absent,{}))
        for setting in [True,{}, {'test_prefixes':['../private/'],'package_roots':{'pkg':'pkg'}},
                        {'test_prefixes':['tests/'],'package_roots':{'pkg':'../pkg'}}]:
            with self.subTest(setting=setting):
                value=json.loads(self.path.read_text());value['repos'][0]['import_contract_intake']=setting
                self.path.write_text(json.dumps(value),encoding='utf-8')
                with self.assertRaises(ValueError):
                    research.configuration(self.path)

    def test_raw_cache_mismatch_is_not_an_eligible_investigation(self):
        self.context.cached.update(self.context.raw)
        original=self.context.snapshot
        def corrupt(repo,ref='main'):
            result=original(repo,ref);result['blobs']['pkg/domain/helper.py']='0'*40
            return result
        self.context.snapshot=corrupt
        with self.assertRaisesRegex(ValueError,'immutable Git blob'):
            self.producer.import_contract_audit(self.spec,{})
        self.assertEqual(self.jobs(),[])


if __name__=='__main__':
    unittest.main()
