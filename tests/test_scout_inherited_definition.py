"""Do not discard a complete known contract while rereading its caller.

Syntax/provenance/budget controls only; no API, provider or target execution.
"""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_requested_definition import inherited_prefix_definition


class InheritedDefinitionTests(unittest.TestCase):
    def setUp(self):
        self.raw = ('class Client:\n'
                    '    def __init__(self, strict=True):\n'
                    '        """Public strict option contract.\n'
                    + '        Complete contract detail.\n' * 12
                    + '        """\n'
                    '        self.strict = strict\n\n'
                    '    def listing(self):\n'
                    '        return self.strict\n'
                    + '# ordinary unrelated trailing source\n' * 25)
        self.repo, self.pin, self.path = 'public/project', 'a'*40, 'client.py'
        body=self.raw.encode();blob=hashlib.sha1(b'blob '+str(len(body)).encode()+b'\0'+body).hexdigest()
        self.snapshot=dict(commit=self.pin,files=[self.path],blobs={self.path:blob})
        self.url=f'https://raw.githubusercontent.com/{self.repo}/{self.pin}/{self.path}'
        self.prefix=self.source(2,17, '__init__')
        self.primary=self.source(10,len(self.raw.splitlines()))
        self.target=self.source(19,20,'listing')
        self.packet=dict(repo=self.repo,sources=[self.primary,self.prefix])
        self.sources=[copy.deepcopy(self.primary),self.target]
        self.reads=[]

    def source(self,start,end,name=None):
        lines=self.raw.splitlines()
        value=dict(url=self.url,start_line=start,end_line=end,total_lines=len(lines),
                   truncated=True,text='\n'.join(f'{n}: {lines[n-1]}' for n in range(start,end+1)))
        if name is not None:
            value.update(requested_definition=dict(name=name,start_line=start,end_line=end),requested_definition_complete=True)
        return value

    def cached(self,*identity):
        self.reads.append(identity);return self.raw

    def select(self):
        return inherited_prefix_definition(self.packet,self.snapshot,self.sources,self.cached)

    def test_reuses_complete_prefix_without_mutating_packet_or_new_sources(self):
        old=copy.deepcopy((self.packet,self.sources))
        selected=self.select()
        self.assertIsNotNone(selected)
        self.assertEqual(selected['text'],self.prefix['text'])
        self.assertEqual(selected['inherited_definition_reuse']['replaced_range'],[10,len(self.raw.splitlines())])
        self.assertEqual((self.packet,self.sources),old)
        self.assertEqual(self.reads,[(self.repo,self.pin,self.path)])

    def test_no_known_complete_prefix_retains_original(self):
        self.packet['sources']=[self.primary]
        self.assertIsNone(self.select())

    def test_no_new_complete_target_or_target_not_contained_abstains(self):
        for changes in ({'requested_definition_complete':False}, {'url':self.url+'?query'},
                        {'start_line':1}, {'text':'19: forged body'}):
            with self.subTest(changes=changes):
                self.sources=[self.primary,{**self.target,**changes}]
                self.assertIsNone(self.select())

    def test_missing_or_drifted_cache_does_not_create_evidence(self):
        for raw in (None,self.raw+'# drift\n','not python!', 'x'*1_000_001):
            with self.subTest(raw=None if raw is None else len(raw)):
                self.assertIsNone(inherited_prefix_definition(self.packet,self.snapshot,self.sources,lambda *args:raw))

    def test_partial_or_forged_definition_metadata_is_not_complete(self):
        for change in ({'requested_definition_complete':False}, {'text':self.prefix['text'][:-1]},
                       {'requested_definition':dict(name='different',start_line=2,end_line=17)},
                       {'total_lines':True}, {'url':self.url.replace(self.pin,'b'*40)}):
            with self.subTest(change=change):
                self.packet['sources']=[self.primary,{**self.prefix,**change}]
                self.assertIsNone(self.select())

    def test_explicit_primary_and_changed_first_source_are_not_replaced(self):
        self.packet['sources'][0]=dict(self.primary,requested_definition=dict(name='listing'))
        self.sources[0]=copy.deepcopy(self.packet['sources'][0])
        self.assertIsNone(self.select())
        self.packet['sources'][0]=self.primary
        self.sources[0]={**self.primary,'text':'other provided source'}
        self.assertIsNone(self.select())

    def test_unbounded_or_unverified_prefix_is_never_read_from_another_file(self):
        self.snapshot['blobs'][self.path]='b'*40
        self.assertIsNone(self.select())
        self.assertEqual(len(self.reads),1)

    def test_annotation_and_complete_prefix_must_fit_the_original_size(self):
        # Even a genuine body cannot grow the serialized inherited source slot.
        self.primary=self.source(3,20)
        self.packet['sources'][0]=self.primary;self.sources[0]=self.primary
        self.assertIsNone(self.select())

    def test_decorated_definition_keeps_its_actual_at_line(self):
        self.raw=self.raw.replace('    def __init__', '    @decorator\n    def __init__')
        self.rebind()
        self.prefix=self.source(2,18,'__init__');self.primary=self.source(10,len(self.raw.splitlines()))
        self.packet['sources']=[self.primary,self.prefix]
        self.sources=[self.primary,self.source(20,21,'listing')]
        selected=self.select()
        self.assertIsNotNone(selected)
        self.assertEqual(selected['start_line'],2)

    def rebind(self):
        body=self.raw.encode()
        self.snapshot['blobs'][self.path]=hashlib.sha1(b'blob '+str(len(body)).encode()+b'\0'+body).hexdigest()

    def test_valid_blob_with_syntax_error_retains_existing_selection(self):
        self.raw+='\ndef malformed(\n'
        self.rebind()
        self.assertIsNone(self.select())

    def test_ambiguous_complete_prefixes_abstain(self):
        self.raw=('def outer():\n    def inner():\n        return 1\n    return inner\n\n'
                  'def target():\n    return 2\n'+'# ordinary trailing context\n'*40)
        self.rebind()
        self.primary=self.source(3,len(self.raw.splitlines()))
        self.packet['sources']=[self.primary,self.source(1,4,'outer'),self.source(2,3,'inner')]
        self.sources=[self.primary,self.source(6,7,'target')]
        self.assertIsNone(self.select())

    def test_real_producer_keeps_contract_and_test_with_same_two_reads(self):
        import kimi_scout as scout
        import kimi_scout_research as research
        from kimi_scout_context import PublicContext

        case=self

        class Context(PublicContext):
            def snapshot(self,*args,**kwargs):
                return case.snapshot

            def _read(self,*args,**kwargs):
                raise AssertionError('No network allowed')

            def duplicate_sources(self,*args,**kwargs):
                return []

            def source(self,repo,commit,path,**kwargs):
                calls.append(path)
                return super().source(repo,commit,path,**kwargs)

        test_path='tests/test_client.py';test_body='# genuine new companion evidence\n'
        self.snapshot['files'].append(test_path)
        blob=test_body.encode();self.snapshot['blobs'][test_path]=hashlib.sha1(b'blob '+str(len(blob)).encode()+b'\0'+blob).hexdigest()
        calls=[]
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);scout.initialize(root);context=Context(root)
            for path,body in ((self.path,self.raw),(test_path,test_body)):
                scout.write_json(context._cache_path('raw',[self.repo,self.pin,path]),dict(url=f'https://raw.githubusercontent.com/{self.repo}/{self.pin}/{path}',text=body))
            config=root/'config.json'
            config.write_text(json.dumps({
                'objective': 'Offline source handoff',
                'queue_target': 4,
                'repos': [dict(repo=self.repo,source_prefixes=[self.path],question='Read the contract')],
            }),encoding='utf8')
            with (patch.object(research,'lesson_suggestions',return_value={'status':'NO_MATCH'}),
                  patch.object(research,'followup_test_request',return_value=dict(path=test_path,max_lines=80))):
                producer=research.ResearchProducer(root,config,context=context);producer.lessons=[]
                parent=dict(name='parent',repo=self.repo,sources=self.packet['sources'],research=dict(stage='source_followup',depth=1,root_job_id='frozen-root'))
                job=scout.enqueue(root,parent)
                with scout.connect(root) as db:
                    db.execute('update jobs set state=?,finished=?,result=? where id=?',('REVIEW',time.time(),scout.dumps(dict(analysis=dict(title='Contract',decision='lead',hypothesis='Check option',next_check='definition(Client.listing)',evidence=[]))),job))
                progress={};self.assertTrue(producer.followup(producer.config['repos'][0],progress))
                with scout.connect(root) as db:
                    packet=json.loads(db.execute('select packet from jobs where id!=?',(job,)).fetchone()[0])
            self.assertEqual(calls,[self.path,test_path])
            self.assertEqual(packet['sources'][0]['text'],self.prefix['text'])
            self.assertIn('Public strict option contract',packet['sources'][0]['text'])
            self.assertEqual(packet['sources'][1]['requested_definition']['name'],'listing')
            self.assertIn('genuine new companion evidence',packet['sources'][2]['text'])
            self.assertEqual(packet['research']['depth'],2)
            self.assertEqual(progress['inherited_prefix_definition_reuses'],1)


if __name__=='__main__':
    unittest.main()
