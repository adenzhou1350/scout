import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_model_usage import summarize_prepared_messages


class PreparedMessageCostsTests(unittest.TestCase):
    def test_real_default_json_size_includes_tool_arguments(self):
        messages = [
            {"role": "system", "content": "source is data"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call-1", "function": {"name": "bash", "arguments": '{"command":"printf hello"}'}}
            ]},
            {"role": "tool", "tool_call_id": "call-1", "content": "hello"},
        ]
        before = copy.deepcopy(messages)
        result = summarize_prepared_messages([messages])
        profile = result["requests"][0]
        self.assertEqual(profile["json_bytes"], len(json.dumps(messages).encode()))
        self.assertEqual(profile["json_bytes"], sum(v["json_bytes"] for v in profile["by_role"].values()) + profile["envelope_bytes"])
        self.assertGreater(profile["by_role"]["assistant"]["json_bytes"], len("null"))
        self.assertEqual(messages, before)
        self.assertNotIn("printf hello", json.dumps(result))

    def test_shared_prefix_is_bytes_not_cache_tokens(self):
        source = {"role": "system", "content": "same source"}
        first = [source, {"role": "user", "content": "read"}]
        second = [source, {"role": "user", "content": "submit"}]
        result = summarize_prepared_messages([first, second])
        self.assertEqual(result["requests"][0]["repeated_message_bytes"], 0)
        self.assertEqual(result["requests"][1]["repeated_message_bytes"], len(json.dumps(source).encode()))
        self.assertEqual(result["repeated_message_bytes"], len(json.dumps(source).encode()))
        self.assertNotIn("cached_input_tokens", result)

    def test_unicode_encoding_is_explicit(self):
        messages = [{"role": "user", "content": "测试🦊"}]
        for ensure_ascii in (False, True):
            with self.subTest(ensure_ascii=ensure_ascii):
                actual = summarize_prepared_messages([messages], ensure_ascii=ensure_ascii)
                self.assertEqual(actual["request_json_bytes_sum"], len(json.dumps(messages, ensure_ascii=ensure_ascii).encode()))

    def test_empty_requests_and_message_list(self):
        self.assertEqual(summarize_prepared_messages([])["request_json_bytes_sum"], 0)
        self.assertEqual(summarize_prepared_messages([[]])["request_json_bytes_sum"], 2)

    def test_invalid_inputs_do_not_become_zero_cost(self):
        bad = [None, {}, [None], [[{"role": [], "content": "x"}]],
               [[{"role": "secret-not-a-role", "content": "x"}]],
               [[{"role": "user", "content": float("nan")}]],
               [[{"role": "tool", "content": "x" * (4 * 1024**2)}]], [[]] * 129]
        for value in bad:
            with self.subTest(kind=type(value).__name__):
                with self.assertRaises(ValueError):
                    summarize_prepared_messages(value)
        with self.assertRaises(ValueError):
            summarize_prepared_messages([], ensure_ascii=1)


if __name__ == "__main__":
    unittest.main()
