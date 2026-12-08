import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_source_order import changed_anchor_windows, changed_envelope_windows


class AnchorWindowTests(unittest.TestCase):
    def texts(self, count=3000):
        old = [f"line_{i}" for i in range(count)]
        return old, list(old)

    def covers(self, plan, line):
        return any(start <= line < start + 120 for start in plan["starts"])

    def test_three_separate_changes_include_the_missed_middle(self):
        old, new = self.texts()
        new[30], new[1700], new[2900] = "first", "middle", "last"
        before, after = "\n".join(old), "\n".join(new)
        baseline = changed_envelope_windows(before, after, 3)
        plan = changed_anchor_windows(before, after, 3)
        self.assertFalse(self.covers(baseline, 1701))
        self.assertTrue(all(self.covers(plan, line) for line in (31, 1701, 2901)))
        self.assertEqual(plan["starts"][0], 1)
        self.assertEqual(len(set(plan["starts"])), 3)
        self.assertEqual(plan["after_sha256"], hashlib.sha256(after.encode()).hexdigest())

    def test_large_span_uses_remaining_slots_without_claiming_completeness(self):
        old, new = self.texts(1500)
        new[700:940] = [f"changed_{i}" for i in range(240)]
        plan = changed_anchor_windows("\n".join(old), "\n".join(new), 3)
        self.assertEqual(len(plan["starts"]), 3)
        self.assertTrue(all(self.covers(plan, line) for line in range(701, 941)))
        self.assertIn("not complete", plan["scope"])

    def test_insert_and_delete_boundaries_do_not_expose_deleted_text(self):
        old, _ = self.texts(900)
        for new in (old[:800] + ["new"] + old[800:], old[:800] + old[801:], old[:-1]):
            with self.subTest(lines=len(new)):
                plan = changed_anchor_windows("\n".join(old), "\n".join(new), 3)
                target = min(len(new), plan["changed_new_start"])
                self.assertTrue(self.covers(plan, target))
                self.assertEqual(len(set(plan["starts"])), 3)

    def test_unsupported_and_no_slot_fallbacks_preserve_original_starts(self):
        for before, after, slots in ((None, "x", 3), ("x", "x", 3), ("x", "", 3),
                                     ("x", "\0", 3), ("a", "b", 1), ("x", "é" * 524288, 3)):
            with self.subTest(slots=slots, after_length=len(after)):
                base = changed_envelope_windows(before, after, slots)
                plan = changed_anchor_windows(before, after, slots)
                self.assertEqual(base["starts"], plan["starts"])
                self.assertEqual(base["selection"], plan["selection"])

    def test_repeated_lines_without_unique_anchors_keep_envelope(self):
        before, after = "same\n" * 2000, "same\n" * 2500
        plan = changed_anchor_windows(before, after, 4)
        self.assertEqual(plan["selection"], "NO_UNIQUE_ANCHORS_ENVELOPE")
        self.assertEqual(plan["starts"], changed_envelope_windows(before, after, 4)["starts"])

    def test_candidate_cap_is_an_explicit_fallback(self):
        old, new = self.texts(2000)
        for i in range(0, 2000, 3):
            new[i] = f"changed_{i}"
        before, after = "\n".join(old), "\n".join(new)
        plan = changed_anchor_windows(before, after, 12)
        self.assertEqual(plan["selection"], "CANDIDATE_LIMIT_ENVELOPE")
        self.assertEqual(plan["starts"], changed_envelope_windows(before, after, 12)["starts"])

    def test_moves_are_deterministic_and_never_add_slots(self):
        old, new = self.texts(1000)
        new[:] = old[:100] + old[700:800] + old[100:700] + old[800:]
        before, after = "\n".join(old), "\n".join(new)
        for slots in (2, 3, 12, 32):
            first = changed_anchor_windows(before, after, slots)
            second = changed_anchor_windows(before, after, slots)
            self.assertEqual(first, second)
            self.assertEqual(first["starts"][0], 1)
            self.assertEqual(len(first["starts"]), slots)
            self.assertEqual(len(set(first["starts"])), slots)


if __name__ == "__main__":
    unittest.main()
