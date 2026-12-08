"""Fixed-observation final actions must not acquire extra evidence."""
import copy
import shlex
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_agent_sandbox_environment import (
    CPUSandboxEnvironment,
    require_literal_submission_command,
)
from test_scout_agent_sandbox_environment import HEALTH, RESULT

MARKER = "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"


def command(script):
    return shlex.join(["python3", "-I", "-S", "-c", script])


class LiteralSubmissionTests(unittest.TestCase):
    def test_rejection_identifies_the_failed_boundary_without_echoing_command(self):
        # V24 retained a missing shell quote and a six-argument Python command.
        # Diagnose those actual failure classes without accepting either one.
        for action, stage in (
            ("python3 -I -S -c 'unfinished", "shell_quoting"),
            ("python3 -I -S -c 'print(1)' extra", "interpreter_argv"),
            (" " + command('print("done")'), "canonical_quoting"),
            (command('print('), "python_syntax"),
            (command('print(open("subject.py").read())'), "literal_prints"),
            ("\ud800", "command_text"),
        ):
            with self.subTest(stage=stage), self.assertRaises(ValueError) as caught:
                require_literal_submission_command(action, marker=MARKER)
            self.assertIn("[" + stage + "]", str(caught.exception))
            self.assertNotIn(action, str(caught.exception))

    def test_returns_literal_conclusion_without_changing_command(self):
        text = 'Verified three cases; dollar text $(not_executed), Unicode 结果.'
        action = command(f'print({MARKER!r}); print({text!r})')
        self.assertEqual(require_literal_submission_command(action, marker=MARKER), (text,))
        self.assertEqual(shlex.join(shlex.split(action)), action)

    def test_rejects_additional_reads_imports_calls_and_nonliteral_output(self):
        for tail in (
            'import pathlib; print(pathlib.Path("subject.py").read_text())',
            'print(open("subject.py").read())',
            'print(__import__("os").listdir())',
            'print(f"{1 + 1}")',
            'print("answer".upper())',
            'print("answer", file=open("notes.txt", "w"))',
            'print(*["answer"])',
            'print(1)',
            'assert True; print("answer")',
        ):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                require_literal_submission_command(
                    command(f'print({MARKER!r}); {tail}'), marker=MARKER
                )

    def test_shell_expansion_and_trailing_actions_are_not_accepted_from_shlex_alone(self):
        unsafe = f'''python3 -I -S -c "print('{MARKER}'); print('$(cat subject.py)')"'''
        self.assertIn("$(cat subject.py)", shlex.split(unsafe)[-1])
        valid = command(f'print({MARKER!r}); print("done")')
        for action in (unsafe, valid + "; cat subject.py", valid + " > result.txt",
                       valid + " | cat", " " + valid, valid + " "):
            with self.subTest(action=action), self.assertRaises(ValueError):
                require_literal_submission_command(action, marker=MARKER)

    def test_isolated_interpreter_marker_and_text_are_required(self):
        for script in (f'print({MARKER!r})', f'print({MARKER!r}); print(" ")',
                       f'print("preface"); print({MARKER!r}); print("done")'):
            with self.subTest(script=script), self.assertRaises(ValueError):
                require_literal_submission_command(command(script), marker=MARKER)
        valid = command(f'print({MARKER!r}); print("done")')
        for action in (valid.replace(" -I", ""), valid.replace(" -S", ""),
                       valid.replace("python3", "python"), "X=1 " + valid,
                       "\ud800", "x" * 8193, valid + "\0"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                require_literal_submission_command(action, marker=MARKER)
        for marker in (None, "", "x\ny", "x\0y", " x ", "x\u2028y", "x\u0085y"):
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                require_literal_submission_command(valid, marker=marker)

    def test_rejection_happens_before_adapter_dispatch_or_action_charge(self):
        class FinalOnly(CPUSandboxEnvironment):
            def _check_action(self, action, cwd=""):
                result = super()._check_action(action, cwd)
                require_literal_submission_command(result, marker=MARKER)
                return result

        requests, records = [], []

        def broker(action, arguments):
            requests.append((action, arguments))
            return copy.deepcopy(RESULT)

        env = FinalOnly(broker, session={"id": "b" * 24, "profile": "cpu"},
                        health=HEALTH, record=lambda *r: records.append(r),
                        allow_dynamic_commands=True)
        with self.assertRaises(ValueError):
            env.execute({"command": "cat subject.py"})
        self.assertEqual((requests, records, env.attempts), ([], [], 0))
        valid = command(f'print({MARKER!r}); print("done")')
        env.execute({"command": valid})
        self.assertEqual((len(requests), env.attempts), (1, 1))
        self.assertEqual(requests[0][1]["command"], valid)


if __name__ == "__main__":
    unittest.main()
