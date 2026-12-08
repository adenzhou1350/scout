"""Complete cached short-file context, without paid calls or dedup loss."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout
import kimi_scout_research as research
from scout_audit_context import contextual_audit_small_file_tail

REPO='a/b'
PATH='src/kernel.py'
COMMIT='a'*40
RAW='def transform(value):\n'+''.join('    value += 1  # boundary\n' for _ in range(204))+'    return value\n'


class Context:
    def __init__(self, raw=RAW):
        self.raw=raw;self.revision=COMMIT;self.source_calls=[]

    @property
    def blob(self):
        data=self.raw.encode()
        return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()

    def snapshot(self, repo, ref='main'):
        return {'commit':self.revision,'files':[PATH],'blobs':{PATH:self.blob}}

    def cached_source_text(self, repo, commit, path):
        assert (repo,commit,path)==(REPO,self.revision,PATH)
        return self.raw

    def source(self, repo, commit, path, hints='', *, start=1, max_lines=120, request_hints=''):
        self.source_calls.append((path,start,max_lines));lines=self.raw.splitlines()
        if start>len(lines):raise ValueError('source start line is beyond end of file')
        end=min(len(lines),start+max_lines-1)
        return {'url':f'https://raw.githubusercontent.com/{repo}/{commit}/{path}',
                'text':'\n'.join(f'{i+1}: {lines[i]}' for i in range(start-1,end)),
                'start_line':start,'end_line':end,'total_lines':len(lines),
                'truncated':start!=1 or end!=len(lines)}


class SmallFilePairTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);scout.initialize(self.root);self.context=Context()
        self.config=self.root/'research-config.json'
        self.config.write_text(json.dumps({'objective':'Offline source context','source_windows':2,'queue_target':4,
            'repos':[{'repo':REPO,'source_prefixes':['src/'],'question':'Check a supported boundary.',
                      'source_small_file_pairs':True}]}))
        self.producer=research.ResearchProducer(self.root,self.config,context=self.context)
        self.producer.lessons=[];self.spec=self.producer.config['repos'][0]
        self.progress=self.producer.state['repos'].setdefault(REPO,{})

    def jobs(self):
        with scout.connect(self.root) as db:
            return [dict(id=r[0],packet=json.loads(r[1])) for r in db.execute('SELECT id,packet FROM jobs ORDER BY created')]

    def aliases(self):
        with scout.connect(self.root) as db:return dict(db.execute('SELECT key,job FROM research_seen'))

    def views(self):
        first=self.context.source(REPO,COMMIT,PATH)
        tail=contextual_audit_small_file_tail(self.context,REPO,self.context.snapshot(REPO),PATH,first)
        return first,tail

    def test_complete_file_one_packet_one_acquisition_and_atomic_window_aliases(self):
        self.assertTrue(self.producer.source_audit(self.spec,self.progress))
        jobs=self.jobs();self.assertEqual(len(jobs),1);sources=jobs[0]['packet']['sources']
        self.assertEqual([(s['start_line'],s['end_line']) for s in sources],[(1,120),(121,206)])
        self.assertEqual('\n'.join(s['text'] for s in sources),'\n'.join(f'{i+1}: {s}' for i,s in enumerate(RAW.splitlines())))
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(jobs[0]['packet'])).encode()),scout.MAX_INPUT_BYTES)
        self.assertEqual(self.context.source_calls,[(PATH,1,120)])
        prefix=f'source:{REPO}:{PATH}:{self.context.blob}:'
        self.assertEqual(self.aliases()[prefix+'1'],jobs[0]['id'])
        self.assertEqual(self.aliases()[prefix+'121'],jobs[0]['id'])
        self.assertFalse(self.producer.source_audit(self.spec,self.progress))
        again=research.ResearchProducer(self.root,self.config,context=self.context)
        self.assertFalse(again.source_audit(again.config['repos'][0],again.state['repos'].setdefault(REPO,{})))
        self.context.revision='b'*40
        self.assertFalse(again.source_audit(again.config['repos'][0],{}))
        self.assertEqual(len(self.jobs()),1)
        self.assertEqual(self.context.source_calls,[(PATH,1,120)])

    def test_disabled_mode_preserves_two_independent_windows(self):
        self.spec['source_small_file_pairs']=False
        self.assertTrue(self.producer.source_audit(self.spec,self.progress))
        self.assertTrue(self.producer.source_audit(self.spec,self.progress))
        self.assertEqual(len(self.jobs()),2)

    def test_changed_prefix_pair_preserves_selection_and_complete_text(self):
        plan={'selection':'CHANGED_ENVELOPE','starts':[1,121],
              'changed_new_start':14,'changed_new_end':181}
        with patch.object(self.producer,'audit_window_plan',return_value=plan):
            self.assertTrue(self.producer.source_audit(self.spec,self.progress))
            job=self.jobs()[0];sources=job['packet']['sources']
            self.assertEqual(len(sources),2)
            self.assertEqual('\n'.join(s['text'] for s in sources),
                             '\n'.join(f'{i+1}: {s}' for i,s in enumerate(RAW.splitlines())))
            self.assertEqual(job['packet']['research']['frontier']['window_selection'],plan)
            self.assertEqual(self.context.source_calls,[(PATH,1,120)])
            prefix=f'source:{REPO}:{PATH}:{self.context.blob}:'
            self.assertEqual(self.aliases()[prefix+'1'],job['id'])
            self.assertEqual(self.aliases()[prefix+'121'],job['id'])
            self.assertEqual(self.progress['source_cursor'],2)
            self.assertFalse(self.producer.source_audit(self.spec,self.progress))

    def test_changed_prefix_budget_fallback_keeps_second_window_unseen(self):
        self.spec['question']='q'*16000
        plan={'selection':'CHANGED_ENVELOPE','starts':[1,121]}
        with patch.object(self.producer,'audit_window_plan',return_value=plan):
            self.assertTrue(self.producer.source_audit(self.spec,self.progress))
            self.assertEqual(len(self.jobs()[0]['packet']['sources']),1)
            self.assertNotIn(f'source:{REPO}:{PATH}:{self.context.blob}:121',self.aliases())
            self.assertEqual(self.progress['source_cursor'],1)
            self.assertTrue(self.producer.source_audit(self.spec,self.progress))
            self.assertEqual(len(self.jobs()),2)

    def test_changed_pair_covers_edge_definition_in_joined_original_windows(self):
        self.context.raw=('# prefix\n'*115+'def finalize(value):\n'
                          +'    value += 1\n'*8+'    return value\n\n\n'
                          +'def dispatch(value):\n'+'    value += 1\n'*65
                          +'    return value\n')
        plan={'selection':'CHANGED_ENVELOPE','starts':[1,121]}
        with patch.object(self.producer,'audit_window_plan',return_value=plan):
            self.assertTrue(self.producer.source_audit(self.spec,self.progress))
        job=self.jobs()[0];sources=job['packet']['sources']
        # Independent windows may expand the edge body at emit time. A complete
        # pair already contains it, so preserve the original 120-line prefix.
        self.assertEqual([(s['start_line'],s['end_line']) for s in sources],[(1,120),(121,194)])
        self.assertEqual('\n'.join(s['text'] for s in sources),
                         '\n'.join(f'{i+1}: {s}' for i,s in enumerate(self.context.raw.splitlines())))
        self.assertEqual(self.aliases()[f'source:{REPO}:{PATH}:{self.context.blob}:121'],job['id'])
        self.assertEqual(self.context.source_calls,[(PATH,1,120)])

    def test_nonstandard_changed_second_start_is_not_aliased_as_121(self):
        plan={'selection':'CHANGED_ENVELOPE','starts':[1,181]}
        with patch.object(self.producer,'audit_window_plan',return_value=plan):
            self.assertTrue(self.producer.source_audit(self.spec,self.progress))
            self.assertEqual(len(self.jobs()[0]['packet']['sources']),1)
            self.assertNotIn(f'source:{REPO}:{PATH}:{self.context.blob}:121',self.aliases())
            self.assertTrue(self.producer.source_audit(self.spec,self.progress))
        self.assertEqual(self.context.source_calls,[(PATH,1,120),(PATH,181,120)])

    def test_changed_pair_does_not_reopen_previously_delivered_independent_windows(self):
        self.spec['source_small_file_pairs']=False
        plan={'selection':'CHANGED_ENVELOPE','starts':[1,121]}
        with patch.object(self.producer,'audit_window_plan',return_value=plan):
            self.assertTrue(self.producer.source_audit(self.spec,self.progress))
            self.assertTrue(self.producer.source_audit(self.spec,self.progress))
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NO_LEAD',result=?",
                       (scout.dumps({'analysis':{'decision':'no_lead'}}),))
            before_results=list(db.execute('SELECT id,state,result FROM jobs ORDER BY id'))
        before_jobs=self.jobs();before_aliases=self.aliases()
        again=research.ResearchProducer(self.root,self.config,context=self.context)
        with patch.object(again,'audit_window_plan',return_value=plan):
            self.assertFalse(again.source_audit(again.config['repos'][0],{}))
        self.assertEqual(self.jobs(),before_jobs)
        self.assertEqual(self.aliases(),before_aliases)
        self.assertEqual(len(self.context.source_calls),2)
        with scout.connect(self.root) as db:
            self.assertEqual(list(db.execute('SELECT id,state,result FROM jobs ORDER BY id')),before_results)

    def test_explicit_or_nonprefix_changed_windows_keep_their_original_selection(self):
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                if explicit:
                    self.spec['source_start_lines']={PATH:[1,121]}
                else:
                    self.spec.pop('source_start_lines',None)
                plan=None if explicit else {'selection':'CHANGED_ENVELOPE','starts':[41,161]}
                with patch.object(self.producer,'audit_window_plan',return_value=plan):
                    self.assertTrue(self.producer.source_audit(self.spec,{}))
                sources=self.jobs()[-1]['packet']['sources']
                self.assertEqual(len(sources),1)
                self.assertNotIn(f'source:{REPO}:{PATH}:{self.context.blob}:121',self.aliases())
                if explicit:
                    # Use a genuinely new source body for the independent arm.
                    self.context.raw=self.context.raw.replace('boundary','next boundary')

    def test_failed_atomic_admission_leaves_no_window_suppressed(self):
        first,tail=self.views();key=f'source:{REPO}:{PATH}:{self.context.blob}:1'
        with patch.object(research.shadow,'record',side_effect=RuntimeError('retained failure')):
            with self.assertRaisesRegex(RuntimeError,'retained failure'):
                self.producer.emit(key,self.spec,[first,tail],'source_audit',
                                   source_aliases=(key.rsplit(':',1)[0]+':121',))
        self.assertFalse(self.jobs());self.assertFalse(self.aliases())

    def test_bad_or_mismatched_cached_evidence_cannot_supply_a_tail(self):
        first,tail=self.views();self.assertIsNotNone(tail)
        for changed in [dict(text=first['text']+'!'),dict(url=first['url'].replace(COMMIT,'b'*40)),
                        dict(start_line=2),dict(end_line=True),dict(total_lines=241)]:
            with self.subTest(changed=changed):
                self.assertIsNone(contextual_audit_small_file_tail(self.context,REPO,self.context.snapshot(REPO),PATH,first|changed))
        snap=self.context.snapshot(REPO);snap['blobs'][PATH]='c'*40
        self.assertIsNone(contextual_audit_small_file_tail(self.context,REPO,snap,PATH,first))

    def test_budget_clipping_falls_back_without_suppressing_unseen_tail(self):
        self.spec['question']='q'*16000
        self.assertTrue(self.producer.source_audit(self.spec,self.progress))
        jobs=self.jobs();self.assertEqual(len(jobs),1);self.assertEqual(len(jobs[0]['packet']['sources']),1)
        self.assertNotIn(f'source:{REPO}:{PATH}:{self.context.blob}:121',self.aliases())
        self.assertEqual(self.progress['source_cursor'],1)
        self.assertTrue(self.producer.source_audit(self.spec,self.progress))
        self.assertEqual(len(self.jobs()),2)

    def test_other_blob_repo_or_unrelated_alias_is_rejected_without_admission(self):
        first,tail=self.views();key=f'source:{REPO}:{PATH}:{self.context.blob}:1'
        for alias in [key.rsplit(':',1)[0]+':241',key.replace(self.context.blob,'f'*40)[:-1]+'121',
                      key.replace('a/b','a/c')[:-1]+'121']:
            with self.subTest(alias=alias),self.assertRaises(ValueError):
                self.producer.emit(key,self.spec,[first,tail],'source_audit',source_aliases=(alias,))
        self.assertFalse(self.jobs());self.assertFalse(self.aliases())

    def test_false_short_file_completeness_after_fitting_has_no_alias_or_job(self):
        first,tail=self.views();key=f'source:{REPO}:{PATH}:{self.context.blob}:1'
        def clip(packet,*args):packet['sources'][1]['text']='121: clipped'
        with patch.object(research,'fit_lesson_context',side_effect=clip):
            with self.assertRaises(research.IncompleteContractEvidence):
                self.producer.emit(key,self.spec,[first,tail],'source_audit',
                                   source_aliases=(key.rsplit(':',1)[0]+':121',))
        self.assertFalse(self.jobs());self.assertFalse(self.aliases())

    def test_flag_requires_a_real_boolean(self):
        original=json.loads(self.config.read_text())
        for bad in [1,'true',None,[]]:
            data=deepcopy(original);data['repos'][0]['source_small_file_pairs']=bad
            self.config.write_text(json.dumps(data))
            with self.subTest(value=bad),self.assertRaises(ValueError):research.configuration(self.config)


if __name__=='__main__':unittest.main()
