from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, configure
from service.scenario import load_steps, play


class AttributionScenario(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "attribution.sqlite3"
        self.app = Application(self.path, configure, ACTIONS)
        self.steps = load_steps(
            Path(__file__).resolve().parent.parent / "fixtures/attribution-demo.json")

    def test_overlapping_window_and_batch_lifecycle_scenario(self):
        result = play(self.app, self.steps)
        self.assertEqual(result["passed"], len(self.steps))

    def test_later_exposure_claims_the_shared_dwell_before_correction(self):
        play(self.app, self.steps[:11])
        first, _ = self.app.dispatch("export-stall-training-labels", {"decision": "sample-1"})
        second, _ = self.app.dispatch("export-stall-training-labels", {"decision": "sample-2"})
        self.assertTrue(all(row["label"] == 0 for row in first["sample"]))
        self.assertEqual(
            [row["label"] for row in second["sample"]],
            [1, 0],
        )

    def test_correction_voids_unsigned_and_keeps_signed_original_readable(self):
        play(self.app, self.steps)
        signed, _ = self.app.dispatch("inspect-training-batch", {"batch": "batch-signed"})
        replacement, _ = self.app.dispatch("inspect-training-batch",
                                           {"batch": "batch-replacement"})
        unsigned, _ = self.app.dispatch("inspect-training-batch", {"batch": "batch-unsigned"})
        self.assertEqual(signed["state"], "superseded")
        self.assertEqual(signed["replaced_by"], "batch-replacement")
        # The signed original still reads the labels captured at its own sign-off.
        self.assertEqual([row["label"] for row in signed["labels"]], [0, 0, 1, 0])
        self.assertEqual(unsigned["state"], "void")
        self.assertEqual(replacement["replacement_of"], "batch-signed")
        self.assertTrue(all(row["label"] == 0 for row in replacement["labels"]))


if __name__ == "__main__":
    unittest.main()
