"""No execution: distinguish saved input integrity from command/test success."""
import copy
import hashlib
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from scout_agent_sandbox_environment import require_persisted_input_integrity, SandboxFailure


class SavedInputTests(unittest.TestCase):
    def setUp(self):
        self.expected = {'source/module.py': hashlib.sha256(b'original').hexdigest()}
        self.result = {'session_id':'a'*24, 'run_id':'b'*24, 'status':'completed',
                       'container_removed':True, 'workspace_persisted':True,
                       'workspace_sha256':dict(self.expected),
                       'persisted_workspace_sha256':{**self.expected, 'new-output':hashlib.sha256(b'output').hexdigest()},
                       'exit_code':0, 'termination':None}

    def test_check_is_pure_and_does_not_fetch_files_or_mutate_inputs(self):
        before=copy.deepcopy((self.expected,self.result))
        with patch('subprocess.run', side_effect=AssertionError('no new action')):
            out=require_persisted_input_integrity(self.result,self.expected)
        self.assertEqual(out['protected_files'],1)
        self.assertEqual(out['run_id'],'b'*24)
        self.assertIn('not command success',out['boundary'])
        self.assertEqual((self.expected,self.result),before)

    def test_missing_new_field_is_not_replaced_by_the_preexecution_map(self):
        del self.result['persisted_workspace_sha256']
        with self.assertRaises(SandboxFailure):require_persisted_input_integrity(self.result,self.expected)

    def test_changed_missing_and_forged_stdout_are_rejected(self):
        for field in ['workspace_sha256','persisted_workspace_sha256']:
            for value in [{}, {'source/module.py':'c'*64}, None, 'not-a-mapping']:
                changed={**self.result,field:value,'stdout':'All protected files unchanged'}
                with self.subTest(field=field,value=value), self.assertRaises(SandboxFailure):
                    require_persisted_input_integrity(changed,self.expected)

    def test_no_attestation_from_unknown_failed_persistence_or_failed_cleanup(self):
        for key,value in [('status','started'),('status','failed'),('workspace_persisted',False),
                          ('workspace_persisted',1),('container_removed',False),('run_id',''),('session_id','bad')]:
            with self.subTest(key=key,value=value), self.assertRaises(SandboxFailure):
                require_persisted_input_integrity({**self.result,key:value},self.expected)

    def test_integrity_does_not_relabel_nonzero_or_timeout_as_passing_tests(self):
        for exit_code,termination in [(3,None),(-9,'timeout')]:
            value={**self.result,'exit_code':exit_code,'termination':termination}
            out=require_persisted_input_integrity(value,self.expected)
            self.assertNotIn('exit_code',out)
            self.assertIn('not command success',out['boundary'])
            self.assertEqual(value['exit_code'],exit_code)

    def test_invalid_expected_inputs_do_not_turn_an_empty_subset_into_success(self):
        for expected in [{},[],{'../escape':'a'*64},{'/absolute':'a'*64},{'file':'not-a-digest'},
                         {'a//b':'a'*64},{'a\\b':'a'*64},{'a\0b':'a'*64}]:
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                require_persisted_input_integrity(self.result,expected)


if __name__ == '__main__':
    unittest.main()
