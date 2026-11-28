import os
import tempfile
import unittest

from pcep.messages import (
    AdminStatus,
    Delegate,
    PcInitiate,
    PcUpd,
    SessionRestart,
    SessionUp,
)
from pcep.recovery import RecoveryPlanner, SnapshotStore
from pcep.state_machine import PcepStateMachine


def build_snapshot():
    sm = PcepStateMachine()
    sm.apply(SessionUp("pce-1"))
    sm.apply(
        PcInitiate("pce-1", 1, "lsp-a", ("R1", "R2", "R3"),
                   AdminStatus.UP, seq=1, epoch=1)
    )
    sm.apply(PcUpd("pce-1", 1, ("R1", "R4", "R3"), seq=2, epoch=1))
    sm.apply(
        PcInitiate("pce-1", 2, "lsp-b", ("R5", "R6"),
                   AdminStatus.UP, seq=1, epoch=1)
    )
    return sm


class SnapshotStoreTest(unittest.TestCase):
    def test_roundtrip(self):
        sm = build_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(os.path.join(tmp, "snap.json"))
            store.save(sm.snapshot())
            loaded = store.load()
        self.assertEqual(loaded["lsps"]["1"]["path"], ["R1", "R4", "R3"])
        self.assertEqual(loaded["sessions"]["pce-1"], "operational")


class RecoveryPlannerTest(unittest.TestCase):
    def setUp(self):
        self.sm = build_snapshot()
        self.snapshot = self.sm.snapshot()
        self.planner = RecoveryPlanner()

    def test_clean_restart_no_conflicts(self):
        observed = {
            "sessions": {"pce-1": "operational"},
            "lsps": {
                "1": {"path": ["R1", "R4", "R3"], "admin_status": "up",
                      "delegated": False},
                "2": {"path": ["R5", "R6"], "admin_status": "up",
                      "delegated": False},
            },
        }
        plan = self.planner.plan(self.snapshot, observed)
        self.assertEqual(plan.conflicting_lsps, [])
        self.assertEqual(plan.failures, {})
        actions = [a.action for a in plan.ordered_actions()]
        self.assertEqual(actions[0], "session-up")
        self.assertEqual(actions.count("redelegate"), 2)
        self.assertNotIn("reapply-update", actions)

    def test_diverged_lsp_resync_order(self):
        observed = {
            "sessions": {"pce-1": "operational"},
            "lsps": {
                "1": {"path": ["R1", "R2", "R3"], "admin_status": "up",
                      "delegated": False},
                "2": {"path": ["R5", "R6"], "admin_status": "up",
                      "delegated": False},
            },
        }
        plan = self.planner.plan(self.snapshot, observed)
        self.assertEqual(plan.conflicting_lsps, [1])
        ordered = plan.ordered_actions()
        kinds = [(a.action, a.plsp_id) for a in ordered]
        self.assertEqual(kinds[0], ("session-up", None))
        sync_idx = kinds.index(("state-sync", 1))
        redelegate_idx = kinds.index(("redelegate", 1))
        reapply_idx = kinds.index(("reapply-update", 1))
        self.assertLess(sync_idx, redelegate_idx)
        self.assertLess(redelegate_idx, reapply_idx)

    def test_missing_lsp_and_dead_session_failures(self):
        observed = {
            "sessions": {},
            "lsps": {
                "2": {"path": ["R5", "R6"], "admin_status": "up",
                      "delegated": False},
            },
        }
        plan = self.planner.plan(self.snapshot, observed)
        self.assertEqual(plan.failures[1], "lsp-missing-after-restart")
        self.assertIn(2, plan.failures)
        self.assertIn("not operational", plan.failures[2])

    def test_unknown_observed_lsp_flagged(self):
        observed = {
            "sessions": {"pce-1": "operational"},
            "lsps": {
                "1": {"path": ["R1", "R4", "R3"], "admin_status": "up",
                      "delegated": False},
                "2": {"path": ["R5", "R6"], "admin_status": "up",
                      "delegated": False},
                "9": {"path": ["X"], "admin_status": "up",
                      "delegated": False},
            },
        }
        plan = self.planner.plan(self.snapshot, observed)
        self.assertIn(9, plan.conflicting_lsps)
        self.assertEqual(plan.failures[9], "unknown-lsp-observed-after-restart")

    def test_full_restart_recovery_cycle(self):
        self.sm.apply(SessionRestart("pce-1", reason="pce-reboot"))
        observed = {
            "sessions": {"pce-1": "operational"},
            "lsps": {
                "1": {"path": ["R1", "R2", "R3"], "admin_status": "up",
                      "delegated": False},
                "2": {"path": ["R5", "R6"], "admin_status": "up",
                      "delegated": False},
            },
        }
        plan = self.planner.plan(self.snapshot, observed)
        self.assertEqual(plan.conflicting_lsps, [1])
        sm2 = PcepStateMachine()
        sm2.apply(SessionUp("pce-1"))
        for plsp_id, lsp_id, path in ((1, "lsp-a", ("R1", "R2", "R3")),
                                      (2, "lsp-b", ("R5", "R6"))):
            sm2.apply(
                PcInitiate("pce-1", plsp_id, lsp_id, path,
                           AdminStatus.UP, seq=1, epoch=2)
            )
        res = sm2.apply(
            PcUpd("pce-1", 1, ("R1", "R4", "R3"), seq=2, epoch=2)
        )
        self.assertTrue(res.accepted)
        self.assertEqual(res.authoritative[1]["path"], ["R1", "R4", "R3"])


if __name__ == "__main__":
    unittest.main()
