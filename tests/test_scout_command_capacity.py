"""Explicit byte policies require real broker capacity; defaults never expand."""
import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'scripts'), str(Path(__file__).resolve().parent)]
from scout_agent_sandbox_environment import CPUSandboxEnvironment, SandboxFailure
from test_scout_agent_sandbox_environment import HEALTH, RESULT


class CommandCapacityTests(unittest.TestCase):
    def environment(self, **overrides):
        self.call = Mock(return_value=copy.deepcopy(RESULT))
        self.record = Mock()
        options = dict(session={'id': 'b'*24, 'profile': 'cpu'}, health=copy.deepcopy(HEALTH),
            record=self.record, allowed_commands=(), allow_dynamic_commands=True,
            action_budget_feedback=True, max_actions=2)
        options.update(overrides)
        return CPUSandboxEnvironment(self.call, **options)

    def health(self, value=16384):
        return HEALTH | {'limits': HEALTH['limits'] | {'command_characters': value}}

    def test_advertisement_alone_never_changes_the_existing_default(self):
        env = self.environment(health=self.health())
        observation = env.execute({'command': 'a'*8193})
        self.assertEqual(observation['returncode'], -1)
        self.assertIn('8192 UTF-8 bytes', observation['output'])
        self.call.assert_not_called()
        saved = env.serialize()['info']['config']['environment']
        self.assertEqual((saved['command_byte_limit'], saved['broker_command_character_limit']), (8192, 16384))

    def test_larger_policy_requires_explicit_valid_advertised_capacity(self):
        for health in (HEALTH, self.health(None), self.health(True), self.health('16384'),
                       self.health(16384.0), self.health(16383)):
            with self.subTest(health=health), self.assertRaisesRegex(ValueError, 'advertised broker'):
                self.environment(health=health, command_byte_limit=16384)
            self.call.assert_not_called()
        for limit in (False, True, None, 0, -1, 16385, 16384.0, '16384'):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.environment(health=self.health(), command_byte_limit=limit)
            self.call.assert_not_called()

    def test_actual_command_bytes_are_not_rewritten_and_budget_is_unchanged(self):
        env = self.environment(health=self.health(), command_byte_limit=16384, max_actions=1)
        command = 'a'*16384
        self.assertEqual(env.execute({'command': command})['returncode'], 0)
        self.assertEqual(self.call.call_args.args, ('run', {'session_id': 'b'*24, 'command': command, 'timeout': 5}))
        with self.assertRaises(SandboxFailure):
            env.execute({'command': 'echo again'})
        self.assertEqual(self.call.call_count, 1)
        self.assertEqual(env.serialize()['info']['config']['environment']['command_byte_limit'], 16384)

    def test_multibyte_rejection_counts_bytes_and_preserves_slot_charging(self):
        env = self.environment(health=self.health(), command_byte_limit=16384)
        command = '🙂'*4097
        self.assertLess(len(command), 8192)
        output = env.execute({'command': command})
        self.assertIn('16388 UTF-8 bytes exceeds 16384', output['output'])
        self.assertEqual(env.attempts, 1)
        self.assertEqual(env.local_rejections, 1)
        self.assertEqual(self.record.call_args.args[1]['limit_bytes'], 16384)
        self.call.assert_not_called()
        with self.assertRaises(ValueError):
            env.check_actions([{'command': command}])
        self.assertEqual(env.attempts, 1)

    def test_literal_policy_uses_the_same_capacity_and_retains_exact_command(self):
        command = 'a'*12000
        env = self.environment(health=self.health(), command_byte_limit=16384,
            allowed_commands=[command], allow_dynamic_commands=False)
        env.check_actions([{'command': command}])
        self.call.assert_not_called()
        env.execute({'command': command})
        self.assertEqual(self.call.call_args.args[1]['command'], command)
        with self.assertRaises(ValueError):
            self.environment(health=self.health(), allowed_commands=[command], allow_dynamic_commands=False)

    def test_model_action_cannot_select_or_override_the_controller_policy(self):
        for limit in (8192, 16384):
            env = self.environment(health=self.health(), command_byte_limit=limit)
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                env.execute({'command': 'a'*10000, 'command_byte_limit': 16384})
            self.assertEqual(env.attempts, 0)
            self.call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
