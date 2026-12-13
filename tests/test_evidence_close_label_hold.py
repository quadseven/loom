import unittest
from bus import evidence_close
from bus import labels

class TestEvidenceCloseLabelHold(unittest.TestCase):
    def test_every_hold_label_holds(self):
        for label in evidence_close.HOLD_LABELS:
            with self.subTest(label=label):
                self.assertTrue(evidence_close.label_hold(["loom:shipped", label]))

    def test_plain_labels_do_not_hold(self):
        self.assertFalse(evidence_close.label_hold(["loom:shipped"]))
        self.assertFalse(evidence_close.label_hold([]))

    def test_a_live_event_wait_does_not_hold_but_other_waits_do(self):
        self.assertFalse(evidence_close.label_hold(["loom:shipped", "wait:live-event"]))
        self.assertTrue(evidence_close.label_hold(["loom:shipped", "wait:blocked"]))
        self.assertTrue(evidence_close.label_hold(["loom:shipped", "wait:incident"]))

    def test_a_person_ask_holds(self):
        self.assertTrue(evidence_close.label_hold(["loom:shipped", labels.NEEDS_HUMAN]))
