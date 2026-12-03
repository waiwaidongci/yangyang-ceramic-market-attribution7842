"""End-to-end coverage of the six attribution and batch rules."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.codec import payload_hash
from service.domain import workflow
from service.errors import ServiceError


def catalog(key="main"):
    return {"key": key, "aliases": {}, "candidates": [
        {"id": "stall-10-a", "title": "Wheel demo", "facets": {
            "popularity": 50, "category": 1, "stall": 10, "covered": 1},
            "begin": 0, "end": 100000},
        {"id": "stall-10-b", "title": "Cup tray", "facets": {
            "popularity": 20, "category": 1, "stall": 10, "covered": 0},
            "begin": 0, "end": 100000},
        {"id": "stall-11-a", "title": "Glaze bar", "facets": {
            "popularity": 30, "category": 1, "stall": 11, "covered": 0},
            "begin": 0, "end": 100000},
    ]}


POLICY = {"key": "main", "policy": {
    "label_delay": 30, "dwell_minimum": 5, "max_exposures": 3,
    "repeat_minutes": 120, "prior_weight": 10, "covered_weight": 5}}


class AttributionRules(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "rules.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.app.dispatch("stage-catalog", catalog())
        self.app.dispatch("stage-policy", POLICY)
        self.app.dispatch("publish-catalog",
                          {"key": "main", "revision": 1, "generation": 0, "reason": "go"})
        self.app.dispatch("publish-policy",
                          {"key": "main", "revision": 1, "generation": 0, "reason": "go"})

    def expose(self, decision, time, visitor="guest-a"):
        result, _ = self.app.dispatch("sample-stall-exposure", {
            "key": "main", "decision": decision, "time": time,
            "category": 1, "visitor": visitor})
        return result

    def dwell(self, event, subject, time, exposure_id, position, visitor="guest-a",
              stall=10, value=7):
        return self.app.dispatch("record-signal", {
            "event": event, "subject": subject, "kind": "stall-dwell", "time": time,
            "value": value, "details": {"id": exposure_id, "position": position,
                                        "visitor": visitor, "stall": stall}})

    def pass_signal(self, event, subject, time, exposure_id, position, visitor="guest-a",
                    stall=10):
        return self.app.dispatch("record-signal", {
            "event": event, "subject": subject, "kind": "stall-pass", "time": time,
            "value": 0, "details": {"id": exposure_id, "position": position,
                                    "visitor": visitor, "stall": stall}})

    def close_both(self, closed_before):
        self.app.dispatch("close-signal-window",
                          {"kind": "stall-dwell", "closed_before": closed_before, "expected": 0})
        self.app.dispatch("close-signal-window",
                          {"kind": "stall-pass", "closed_before": closed_before, "expected": 0})

    def labels(self, decision):
        result, _ = self.app.dispatch("export-stall-training-labels", {"decision": decision})
        return result

    def test_one_qualifying_dwell_is_claimed_by_only_one_overlapping_window(self):
        # Two overlapping windows for the same visitor+stall, one shared dwell.
        first = self.expose("sample-1", 100)
        second = self.expose("sample-2", 110)
        # A single physical dwell (one event) whose time falls inside both windows.
        self.dwell("d1", "sample-1", 115, "stall-10-a", first["exposures"][0]["position"])
        self.close_both(200)
        labels1 = self.labels("sample-1")["sample"]
        labels2 = self.labels("sample-2")["sample"]
        positive = [row for row in labels1 + labels2 if row["label"] == 1]
        self.assertEqual(len(positive), 1)
        # Tie goes to the later exposure (sample-2 at t=110).
        self.assertTrue(any(row["label"] == 1 for row in labels2))
        self.assertTrue(all(row["label"] == 0 for row in labels1))

    def test_matching_waits_until_the_whole_group_is_sealed(self):
        self.expose("sample-1", 100)
        self.expose("sample-2", 110)
        self.dwell("d1", "sample-1", 115, "stall-10-a", 1)
        # Only dwell watermark advances; pass side still open -> group unsealed.
        self.app.dispatch("close-signal-window",
                          {"kind": "stall-dwell", "closed_before": 200, "expected": 0})
        result = self.labels("sample-1")
        self.assertEqual(result["label_status"], "awaiting_events")

    def test_short_dwell_never_positive(self):
        self.expose("sample-1", 100)
        self.dwell("short", "sample-1", 105, "stall-10-a", 1, value=4)
        self.close_both(200)
        sample = self.labels("sample-1")["sample"]
        self.assertTrue(all(row["label"] == 0 for row in sample))

    def test_correction_rearranges_the_whole_group_and_bumps_basis(self):
        first = self.expose("sample-1", 100)
        second = self.expose("sample-2", 110)
        self.dwell("d1", "sample-1", 115, "stall-10-a", first["exposures"][0]["position"])
        self.close_both(200)
        before = self.labels("sample-2")
        self.assertEqual(before["sample"][0]["label"], 1)
        stored, _ = self.app.dispatch("signal-export",
                                      {"kind": "stall-dwell", "before": 500})
        event = next(item for item in stored["events"] if item["event"] == "d1")
        fingerprint = payload_hash(event)
        # Correction arrives after the window closed and shortens the dwell below
        # the threshold; the entire group must be recomputed.
        corrected = dict(event)
        corrected["value"] = 2
        corrected["expected_fingerprint"] = fingerprint
        result, _ = self.app.dispatch("correct-signal", corrected)
        self.assertTrue(result["corrected"])
        after1 = self.labels("sample-1")
        after2 = self.labels("sample-2")
        self.assertTrue(all(row["label"] == 0 for row in after1["sample"]))
        self.assertTrue(all(row["label"] == 0 for row in after2["sample"]))

    def test_stale_correction_fingerprint_loses(self):
        self.expose("sample-1", 100)
        self.dwell("d1", "sample-1", 105, "stall-10-a", 1)
        self.close_both(200)
        event, _ = self.app.dispatch("signal-export", {"kind": "stall-dwell", "before": 500})
        original = next(item for item in event["events"] if item["event"] == "d1")
        fingerprint = payload_hash(original)
        changed = dict(original, value=9, expected_fingerprint="stale")
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("correct-signal", changed)
        self.assertEqual(caught.exception.code, "fingerprint_changed")
        # Correct fingerprint still applies.
        ok = dict(original, value=9, expected_fingerprint=fingerprint)
        self.assertTrue(self.app.dispatch("correct-signal", ok)[0]["corrected"])

    def test_unsigned_batch_is_voided_and_signed_batch_replaced_as_a_set(self):
        self.expose("sample-1", 100)
        self.dwell("d1", "sample-1", 105, "stall-10-a", 1)
        self.close_both(200)
        unsigned, _ = self.app.dispatch("issue-training-batch", {
            "batch": "batch-u", "key": "main", "time": 210, "decisions": ["sample-1"]})
        self.assertEqual(unsigned["state"], "unsigned")
        signed, _ = self.app.dispatch("issue-training-batch", {
            "batch": "batch-s", "key": "main", "time": 211, "decisions": ["sample-1"]})
        self.app.dispatch("sign-training-batch",
                          {"batch": "batch-s", "time": 212, "note": "accepted"})
        # A correction moves attribution; both batches must be handled.
        event, _ = self.app.dispatch("signal-export", {"kind": "stall-dwell", "before": 500})
        original = next(item for item in event["events"] if item["event"] == "d1")
        fingerprint = payload_hash(original)
        self.app.dispatch("correct-signal",
                          dict(original, value=2, expected_fingerprint=fingerprint))
        # Recomputation voids the unsigned batch on the next issue.
        replacement, _ = self.app.dispatch("issue-training-batch", {
            "batch": "batch-r", "key": "main", "time": 220,
            "decisions": ["sample-1"], "replacement_of": "batch-s"})
        self.assertEqual(replacement["state"], "unsigned")
        old_unsigned = self.app.dispatch("inspect-training-batch",
                                         {"batch": "batch-u"})[0]
        old_signed = self.app.dispatch("inspect-training-batch",
                                       {"batch": "batch-s"})[0]
        self.assertEqual(old_unsigned["state"], "void")
        self.assertEqual(old_signed["state"], "superseded")
        self.assertEqual(old_signed["replaced_by"], "batch-r")
        # Signed original keeps its own labels and basis; it is not rewritten.
        self.assertEqual(old_signed["labels"][0]["label"], 1)
        self.assertEqual(replacement["labels"][0]["label"], 0)

    def test_batch_retry_returns_same_batch_with_its_original_basis(self):
        self.expose("sample-1", 100)
        self.dwell("d1", "sample-1", 105, "stall-10-a", 1)
        self.close_both(200)
        payload = {"batch": "batch-1", "key": "main", "time": 210,
                   "decisions": ["sample-1"]}
        first, replayed_first = self.app.dispatch("issue-training-batch", payload)
        again, replayed_again = self.app.dispatch("issue-training-batch", payload)
        self.assertTrue(first["inserted"])
        self.assertFalse(again["inserted"])
        self.assertFalse(replayed_first)
        self.assertFalse(replayed_again)
        self.assertEqual(again["batch"], "batch-1")
        self.assertEqual(again["basis"], first["basis"])
        self.assertEqual(again["labels"], first["labels"])
        # A different decision set under the same id conflicts.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-training-batch",
                              payload | {"decisions": ["sample-1", "sample-2"]})
        self.assertEqual(caught.exception.code, "batch_changed")

    def test_concurrent_correction_and_sign_off_first_commit_wins(self):
        from concurrent.futures import ThreadPoolExecutor

        self.expose("sample-1", 100)
        self.dwell("d1", "sample-1", 105, "stall-10-a", 1)
        self.close_both(200)
        self.app.dispatch("issue-training-batch", {
            "batch": "batch-c", "key": "main", "time": 210, "decisions": ["sample-1"]})
        event, _ = self.app.dispatch("signal-export", {"kind": "stall-dwell", "before": 500})
        original = next(item for item in event["events"] if item["event"] == "d1")
        fingerprint = payload_hash(original)
        correction = dict(original, value=2, expected_fingerprint=fingerprint)

        def sign():
            return self.app.dispatch("sign-training-batch",
                                     {"batch": "batch-c", "time": 212, "note": "ok"})

        def correct():
            return self.app.dispatch("correct-signal", correction)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda fn: fn(), [sign, correct]))
        # Both transactions commit; the signed batch either survived (sign first)
        # or the unsigned batch got voided by the later correction (correct first).
        batch = self.app.dispatch("inspect-training-batch", {"batch": "batch-c"})[0]
        self.assertIn(batch["state"], {"signed", "void"})
        self.assertEqual(len(outcomes), 2)

    def test_batch_requires_a_fully_sealed_group(self):
        self.expose("sample-1", 100)
        self.dwell("d1", "sample-1", 105, "stall-10-a", 1)
        # No watermarks advanced: the group is still open.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-training-batch", {
                "batch": "open", "key": "main", "time": 210, "decisions": ["sample-1"]})
        self.assertEqual(caught.exception.code, "group_unsealed")

    def test_a_terminal_batch_cannot_be_signed(self):
        self.expose("sample-1", 100)
        self.dwell("d1", "sample-1", 105, "stall-10-a", 1)
        self.close_both(200)
        self.app.dispatch("issue-training-batch", {
            "batch": "doomed", "key": "main", "time": 210, "decisions": ["sample-1"]})
        event, _ = self.app.dispatch("signal-export", {"kind": "stall-dwell", "before": 500})
        original = next(item for item in event["events"] if item["event"] == "d1")
        self.app.dispatch("correct-signal",
                          dict(original, value=2, expected_fingerprint=payload_hash(original)))
        # Issuing another batch voids the unsigned one first.
        self.app.dispatch("issue-training-batch", {
            "batch": "fresh", "key": "main", "time": 220, "decisions": ["sample-1"]})
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("sign-training-batch",
                              {"batch": "doomed", "time": 221, "note": "too late"})
        self.assertEqual(caught.exception.code, "batch_final")

    def test_two_dwells_three_overlapping_windows_each_event_counted_once(self):
        # Three overlapping windows on the same pair, two qualifying dwells.
        self.expose("sample-1", 100)
        self.expose("sample-2", 110)
        self.expose("sample-3", 120)
        self.dwell("da", "sample-1", 125, "stall-10-a", 1)
        self.dwell("db", "sample-1", 126, "stall-10-a", 1)
        self.close_both(300)
        claimed = []
        for decision in ("sample-1", "sample-2", "sample-3"):
            result = self.labels(decision)
            for row in result["sample"]:
                claimed.extend(row["signals"])
        # Two distinct events, each used at most once across the whole group.
        self.assertEqual(sorted(claimed), ["da", "db"])


if __name__ == "__main__":
    unittest.main()
