"""Keep literal source routing across issue excerpting, without extra reads."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import kimi_scout as scout
import kimi_scout_context as context
import kimi_scout_research as research
import scout_issue_excerpt as excerpts
from tests.test_kimi_scout_research import Context

REPO='owner/project'
PATH='pkg/models/target/ops/route.py'
HINT='models/target/ops/route.py'
WRONG='pkg/models/other/dense.py'


class LiteralIssuePaths(unittest.TestCase):
    def test_compact_traceback_paths_keep_directory_identity_and_report_order(self):
        text=('```text\n'
              '  model/ops/route.py:127 apply_weights\r\n'
              '  ... model/cpu/runner.py:21 in run\n'
              '  model/ops/route.py:130 apply_weights\n'
              '```\nThen inspect `src/helper.py`.')
        self.assertEqual(excerpts.issue_source_path_hints(text),
                         ['model/ops/route.py','model/cpu/runner.py','src/helper.py'])
        invalid=('  /tmp/model/ops/route.py:127 apply_weights\n'
                 '  https://example.invalid/model/ops/route.py:127 apply_weights\n'
                 '  C:\\model\\route.py:127 apply_weights\n'
                 '  model/../route.py:127 apply_weights\n'
                 '  model/ops/route.py:0 apply_weights\n'
                 '  model/ops/route.py:127 not a traceback frame\n'
                 '  message model/ops/route.py:127 apply_weights\n')
        self.assertEqual(excerpts.issue_source_path_hints(invalid),[])
        self.assertEqual(excerpts.issue_source_path_hints('x'*16000+'\nsrc/late.py:1 run'),[])
        many='\n'.join(f'src/item{i}.py:{i+1} run'for i in range(20))
        self.assertEqual(excerpts.issue_source_path_hints(many),[f'src/item{i}.py'for i in range(8)])

    def test_middle_traceback_path_prevents_a_same_basename_backend_substitution(self):
        wrong='pkg/linear/mxfp8/deep_gemm.py'
        target='pkg/linear/scaled_mm/deep_gemm.py'
        hint='linear/scaled_mm/deep_gemm.py'
        with tempfile.TemporaryDirectory() as temporary:
            body=('deep_gemm.py warmup failure\n'+'environment log\n'*700+
                  '\n  '+hint+':127 apply_block_scaled_mm\n'+'trailer log\n'*700+'AUTHOR_TAIL')
            api='https://api.github.com/repos/'+REPO
            calls=[]
            def fetch(url,**kwargs):
                calls.append(url)
                return json.dumps({'private':False,'full_name':REPO,'visibility':'public'}if url==api else
                    [{'number':1,'title':'deep_gemm.py warmup failure','body':body,'updated_at':'now'}])
            reader=context.PublicContext(Path(temporary)/'public')
            with patch.object(context.scout,'fetch',side_effect=fetch):
                item=reader.issue_page(REPO)[0]
            self.assertEqual(item['source_path_hints'],[hint])
            self.assertNotIn(hint,item['body'])
            self.assertEqual(len(calls),2)
            root=Path(temporary)/'run'
            scout.initialize(root)
            cfg=Path(temporary)/'config.json'
            cfg.write_text(json.dumps({'objective':'Traceback path identity','queue_target':4,
                'repos':[{'repo':REPO,'source_prefixes':['pkg/'],'question':'Check the observed caller'}]}))
            fake=Context()
            fake.snapshot=lambda *a,**k:{'commit':'a'*40,'files':[wrong,target],'blobs':{wrong:'b'*40,target:'c'*40}}
            fake.issue_page=lambda *a,**k:[item]
            producer=research.ResearchProducer(root,cfg,context=fake)
            producer.lessons=[]
            with patch.object(research,'lesson_suggestions',return_value={'status':'NO_MATCH'}):
                self.assertTrue(producer.issue(producer.config['repos'][0],{}))
            self.assertEqual(len(fake.calls),1)
            self.assertEqual(fake.calls[0][2],target)
            with scout.connect(root)as db:
                packet=json.loads(db.execute('SELECT packet FROM jobs').fetchone()[0])
            self.assertTrue(packet['sources'][1]['url'].endswith('/'+target))
            self.assertLessEqual(len((scout.SYSTEM+scout.dumps(packet)).encode()),scout.MAX_INPUT_BYTES)

    def test_extracts_only_bounded_literal_relative_paths(self):
        text=('An incidental make-dense.py script. `'+HINT+'::select` '
              '`src/worker.py:10-20` `src/worker.py` `https://other.invalid/src/foo.py` '
              '`../src/secret.py` `/etc/passwd.py` `src\\file.py` `route.py`')
        self.assertEqual(excerpts.issue_source_path_hints(text),[HINT,'src/worker.py'])
        self.assertEqual(excerpts.issue_source_path_hints('x'*16000+' `src/late.py`'),[])
        self.assertEqual(excerpts.issue_source_path_hints('`src/'+'a'*10000+'.py`'),[])
        self.assertEqual(excerpts.issue_source_path_hints('```src/not_inline.py```'),[])
        self.assertEqual(excerpts.issue_source_path_hints(' '.join(f'`src/item{i}.py`' for i in range(20))),
                         [f'src/item{i}.py' for i in range(8)])

    def test_only_unambiguous_observed_case_sensitive_suffixes_are_routing_hints(self):
        snapshot={'files':[PATH,WRONG,'src/kernel.py','alt/src/kernel.py','src/data.bin']}
        self.assertEqual(research.issue_literal_source_paths(snapshot,[HINT,'src/kernel.py','new/missing.py']),[PATH,'src/kernel.py'])
        # A full observed path is unambiguous even if a longer sibling ends in
        # the same text; only partial matches require uniqueness.
        self.assertEqual(research.issue_literal_source_paths(snapshot,['kernel.py','target/ops/Route.py','data.bin']),[])
        self.assertEqual(research.issue_literal_source_paths({'files':[PATH,'vendor/'+HINT]},[HINT]),[])
        for invalid in (None,{},'src/file.py',[None],['/tmp/x.py'],['src/../x.py'],['https://x/src/x.py']):
            self.assertEqual(research.issue_literal_source_paths(snapshot,invalid),[])

    def test_page_preserves_named_middle_path_but_not_hidden_report_prose(self):
        with tempfile.TemporaryDirectory() as temporary:
            body='make-dense.py problem\n'+'header log\n'*700+'\n`'+HINT+'::select`\n'+'trailer log\n'*700+'AUTHOR_TAIL'
            api='https://api.github.com/repos/'+REPO
            calls=[]
            def fetch(url,**kwargs):
                calls.append(url)
                return json.dumps({'private':False,'full_name':REPO,'visibility':'public'} if url==api else
                    [{'number':1,'title':'Report','body':body,'updated_at':'now'}])
            reader=context.PublicContext(Path(temporary)/'public')
            with patch.object(context.scout,'fetch',side_effect=fetch):
                item=reader.issue_page(REPO)[0]
            self.assertEqual(item['source_path_hints'],[HINT])
            self.assertNotIn(HINT,item['body'])
            self.assertLessEqual(len(item['body']),5000)
            self.assertTrue(item['body'].endswith('AUTHOR_TAIL'))
            self.assertEqual(len(calls),2)

            scout.initialize(Path(temporary)/'run')
            cfg=Path(temporary)/'config.json'
            config_value = dict(objective='Source-bound routing',queue_target=4,
                                repos=[dict(repo=REPO,source_prefixes=['pkg/'],question='Check actual caller')])
            cfg.write_text(json.dumps(config_value),encoding='utf8')
            fake=Context()
            fake.snapshot=lambda *a,**k:dict(commit='a'*40,files=[WRONG,PATH],blobs={WRONG:'b'*40,PATH:'c'*40})
            fake.issue_page=lambda *a,**k:[item]
            producer=research.ResearchProducer(Path(temporary)/'run',cfg,context=fake)
            producer.lessons=[]
            with patch.object(research,'lesson_suggestions',return_value={'status':'NO_MATCH'}):
                self.assertTrue(producer.issue(producer.config['repos'][0],{}))
            with scout.connect(producer.root) as db:
                packet=json.loads(db.execute('select packet from jobs').fetchone()[0])
            self.assertEqual(len(fake.calls),1)
            self.assertEqual(fake.calls[0][2],PATH)
            self.assertTrue(packet['sources'][1]['url'].endswith('/'+PATH))
            self.assertTrue(packet['sources'][0]['truncated'])
            self.assertEqual(packet['sources'][0]['source_path_routing'],
                {'origin':'literal_public_issue_body_before_excerpt','observed_path':PATH})
            self.assertLessEqual(len((scout.SYSTEM+scout.dumps(packet)).encode()),scout.MAX_INPUT_BYTES)

    def test_legacy_page_without_hints_keeps_original_ranking(self):
        snapshot={'files':[WRONG,PATH]}
        self.assertEqual(research.issue_literal_source_paths(snapshot,[]),[])
        self.assertEqual(research.relevant_paths(snapshot,'make-dense.py conversion')[0],WRONG)

    def test_next_check_resolves_unique_qualified_init_suffix(self):
        target='vllm/vllm_flash_attn/__init__.py'
        other='vllm/v1/attention/backends/fa_utils.py'
        snapshot={'files':[target,other,'tests/test_streaming_input.py']}
        hints='attention fa_utils.py test_streaming_input.py'
        self.assertNotIn(target,research.relevant_paths(snapshot,hints))
        selected=research.relevant_paths(snapshot,hints,
            priority_hints='Inspect `vllm_flash_attn/__init__.py` before backend selection')
        self.assertEqual(selected[0],target)
        self.assertNotIn(target,research.relevant_paths(snapshot,hints,exclude=[target],
            priority_hints='Inspect `vllm_flash_attn/__init__.py`'))

    def test_next_check_suffix_abstains_on_ambiguity_urls_and_bad_case(self):
        target='pkg/extension/__init__.py'
        other='pkg/attention_backend.py'
        for request,files in (
            ('Inspect `extension/__init__.py`',[target,'alt/extension/__init__.py',other]),
            ('Inspect `Extension/__init__.py`',[target,other]),
            ('Inspect `wrong/extension/__init__.py`',[target,other]),
            ('Inspect `https://other.invalid/extension/__init__.py`',[target,other]),
            ('Inspect `/extension/__init__.py`',[target,other]),
            ('Inspect `../extension/__init__.py`',[target,other]),
            ('Inspect `__init__.py`',[target,other]),
        ):
            with self.subTest(request=request):
                self.assertEqual(research.relevant_paths({'files':files},
                    'attention_backend.py',priority_hints=request),[other])

    def test_already_visible_full_observed_path_keeps_existing_priority(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);scout.initialize(root)
            cfg=root/'config.json'
            config_value = dict(objective='Existing explicit path',queue_target=4,
                                repos=[dict(repo=REPO,source_prefixes=['pkg/'],question='Check caller')])
            cfg.write_text(json.dumps(config_value),encoding='utf8')
            fake=Context()
            fake.snapshot=lambda *a,**k:dict(commit='a'*40,files=[WRONG,PATH],blobs={WRONG:'b'*40,PATH:'c'*40})
            fake.issue_page=lambda *a,**k:[dict(number=1,title='Read '+PATH,body='Other reference',
                source_path_hints=[WRONG],html_url='https://github.com/'+REPO+'/issues/1')]
            producer=research.ResearchProducer(root,cfg,context=fake);producer.lessons=[]
            with patch.object(research,'lesson_suggestions',return_value={'status':'NO_MATCH'}):
                self.assertTrue(producer.issue(producer.config['repos'][0],{}))
            self.assertEqual(fake.calls[0][2],PATH)
            self.assertEqual(len(fake.calls),1)


if __name__=='__main__':
    unittest.main()
