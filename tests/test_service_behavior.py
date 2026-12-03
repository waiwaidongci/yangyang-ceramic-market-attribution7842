import unittest

from service.domain import policy
from service.scenario import play

from . import test_policy


class StallSampleValidity(unittest.TestCase):
    setUp = test_policy.ServicePolicy.setUp
    bootstrap = test_policy.ServicePolicy.bootstrap

    def test_labels_distinguish_false_and_unready(self):
        play(self.app, self.steps)
        result, _ = self.app.dispatch("export-stall-training-labels", {"decision": "sample-1"})
        self.assertEqual([(row["id"], row["label"]) for row in result["sample"]],
                         [("clay-demos", 1), ("clay-glaze", 0)])

    def test_repeat_window_suppresses_prior_stalls_for_same_visitor(self):
        self.bootstrap()
        original, _ = self.app.dispatch(policy.ACTION, self.call)
        self.assertEqual(original["count"], 2)
        next_call = self.call | {"decision": "sample-2", "time": 126}
        next_sample, _ = self.app.dispatch(policy.ACTION, next_call)
        self.assertEqual([row["id"] for row in next_sample["exposures"]], ["clay-sales"])
        third, _ = self.app.dispatch(policy.ACTION, next_call | {"decision": "sample-3", "visitor": "guest-b"})
        self.assertEqual(third["count"], 2)

    def test_signals_at_exactly_label_window_end_are_outside(self):
        from service.errors import ServiceError

        self.bootstrap()
        self.app.dispatch(policy.ACTION, self.call)
        signal = next(step.data for step in self.steps if step.action == "record-signal" and not step.error)
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch("record-signal", signal | {"time": 150})
        self.assertEqual(error.exception.code, "outside_attribution_window")
