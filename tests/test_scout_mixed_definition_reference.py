"""Serve both explicit cached targets within the existing two-read budget."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import kimi_scout as scout
from kimi_scout_context import PublicContext
from kimi_scout_research import ResearchProducer
from scout_symbol_references import cached_definition_reference_requests


class MixedCachedSelectionTests(unittest.TestCase):
    def setUp(self):
        self.repo,self.commit,self.path='owner/project','a'*40,'src/runner.py'
        self.url=f'https://raw.githubusercontent.com/{self.repo}/{self.commit}/{self.path}'
        self.raw=('raise RuntimeError("source must not execute")\nclass MoERunner:\n'+
                  '\n'*100+'    def apply_transform(self, value):\n        return self.norm(value)\n'+
                  '\n'*100+'    def scale_output(self, value):\n        return value * self.factor\n')
        body=self.raw.encode()
        blob=hashlib.sha1(b'blob '+str(len(body)).encode()+b'\0'+body).hexdigest()
        self.packet=dict(repo=self.repo,sources=[dict(url=self.url,start_line=1,end_line=2)])
        self.snapshot=dict(commit=self.commit,files=[self.path],blobs={self.path:blob})
        self.cache=Mock(return_value=self.raw)

    def select(self,request='definition(MoERunner.apply_transform) and references(factor)'):
        return cached_definition_reference_requests(self.packet,self.snapshot,dict(next_check=request),self.cache)

    def test_two_targets_share_one_verified_cached_read_and_preserve_order(self):
        result=self.select()
        self.assertEqual(len(result),2)
        self.assertEqual(result[0]['request_hints'],'definition(MoERunner.apply_transform)')
        self.assertNotIn('start',result[0])
        self.assertEqual(result[1]['request_hints'],'references(factor)')
        self.assertEqual(result[1]['max_lines'],80)
        self.cache.assert_called_once_with(self.repo,self.commit,self.path)
        self.cache.reset_mock()
        reverse=self.select('references(factor); definition(MoERunner.apply_transform)')
        self.assertEqual(reverse,list(reversed(result)))
        self.cache.assert_called_once_with(self.repo,self.commit,self.path)

    def test_malformed_extra_or_unsupported_targets_keep_old_fallback_without_cache(self):
        for text in (None,42,'definition(MoERunner.apply_transform)',
                     'definition(MoERunner.apply_transform) references(factor) references(norm)',
                     'definition(MoERunner.apply_transform, other) references(factor)',
                     'definition(MoERunner.apply_transform) references(factor())',
                     'definition(\nMoERunner.apply_transform) references(factor)',
                     'xdefinition(MoERunner.apply_transform) references(factor)'):
            with self.subTest(text=text):
                self.assertEqual(self.select(text),[])
        self.cache.assert_not_called()

    def test_bad_or_missing_raw_blob_identity_never_composes_a_pair(self):
        for value in (None,'b'*40):
            with self.subTest(blob=value):
                self.snapshot['blobs'][self.path]=value
                self.assertEqual(self.select(),[])
        self.cache.return_value=None
        self.assertEqual(self.select(),[])

    def test_drift_or_untrusted_source_does_not_create_a_fetch_target(self):
        for url in (self.url.replace(self.commit,'b'*40),
                    self.url.replace('raw.githubusercontent.com','evil.invalid'),
                    self.url+'?override=1'):
            with self.subTest(url=url):
                self.packet['sources'][0]['url']=url
                self.assertEqual(self.select(),[])
        self.cache.assert_not_called()

    def test_absent_definition_or_already_supplied_references_abstain(self):
        self.assertEqual(self.select('definition(MoERunner.absent) references(factor)'),[])
        self.packet['sources'][0]['end_line']=len(self.raw.splitlines())
        self.assertEqual(self.select(),[])

    def test_ambiguous_owners_in_supplied_files_are_not_chosen_by_packet_order(self):
        second='src/other.py'
        self.packet['sources'].append(dict(url=self.url.replace(self.path,second),start_line=1,end_line=2))
        self.snapshot['files'].append(second)
        self.snapshot['blobs'][second]=self.snapshot['blobs'][self.path]
        self.assertEqual(self.select(),[])


class MixedDefinitionReferenceTests(unittest.TestCase):
    def test_followup_keeps_definition_and_reference_without_another_fetch(self):
        repo,commit,path='owner/project','a'*40,'src/runner.py'
        url=f'https://raw.githubusercontent.com/{repo}/{commit}/{path}'
        raw=('class MoERunner:\n'+ '\n'*100+
             '    def apply_transform(self, value):\n        return self.norm(value)\n'+
             '\n'*100+
             '    def scale_output(self, value):\n        return value * self.factor\n'+
             '\n'*100+
             '    def forward(self, value):\n        return self.apply_transform(value) * self.factor\n')
        body=raw.encode();blob=hashlib.sha1(b'blob '+str(len(body)).encode()+b'\0'+body).hexdigest()
        snapshot=dict(commit=commit,files=[path],blobs={path:blob})
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);scout.initialize(root)
            config=root/'config.json'
            scout.write_json(config,dict(objective='Read both requested targets',queue_target=4,
                                        repos=[dict(repo=repo,source_prefixes=['src/'],question='Inspect actual evidence')]))
            reader=PublicContext(root)
            producer=ResearchProducer(root,config,context=reader);producer.lessons=[]
            spec=producer.config['repos'][0]
            with patch.object(reader,'snapshot',return_value=snapshot),patch.object(reader,'_read',return_value=raw):
                primary=reader.source(repo,commit,path,start=306,max_lines=4)
            self.assertIn('def forward',primary['text'])
            producer.emit('old',spec,[primary],'source_audit')
            analysis=dict(title='Transform order',hypothesis='Need the body and scale caller',
                          decision='needs_context',evidence=[],
                          next_check='definition(MoERunner.apply_transform) and references(factor)')
            with scout.connect(root) as db:
                db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',finished=1,result=?",(json.dumps(dict(analysis=analysis)),))
            with (patch.object(reader,'snapshot',return_value=snapshot),
                  patch.object(reader,'duplicate_sources',return_value=[]),
                  patch.object(reader,'_read',side_effect=AssertionError('cached evidence must not fetch')),
                  patch.object(reader,'source',wraps=reader.source) as reads):
                self.assertTrue(producer.followup(spec,{}))
                self.assertEqual(reads.call_count,2)
            with scout.connect(root) as db:
                packet=json.loads(db.execute('SELECT packet FROM jobs ORDER BY created DESC LIMIT 1').fetchone()[0])
            definitions=[s for s in packet['sources'] if s.get('requested_definition',{}).get('name')=='apply_transform']
            self.assertEqual(len(definitions),1)
            self.assertTrue(definitions[0]['requested_definition_complete'])
            self.assertIn('return self.norm(value)',definitions[0]['text'])
            self.assertTrue(any('return value * self.factor' in s['text'] for s in packet['sources']))


if __name__=='__main__':
    unittest.main()
