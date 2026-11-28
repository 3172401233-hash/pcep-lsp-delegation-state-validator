import unittest

from pcep.messages import (
    AdminStatus,
    ConfirmRouterState,
    Delegate,
    LocalConfigChange,
    PcInitiate,
    PcUpd,
    SessionRestart,
    SessionUp,
)
from pcep.state_machine import LspStatus, PcepStateMachine, SessionState


def make_machine_with_lsp():
    sm = PcepStateMachine()
    sm.apply(SessionUp("pce-1"))
    sm.apply(
        PcInitiate(
            session_id="pce-1",
            plsp_id=1,
            lsp_id="lsp-a",
            path=("R1", "R2", "R3"),
            admin_status=AdminStatus.UP,
            seq=1,
            epoch=1,
        )
    )
    return sm


class DualEndUpdateTest(unittest.TestCase):
    """PCE update and router-local change race on the same LSP."""

    def test_pce_update_wins_over_local_change(self):
        sm = make_machine_with_lsp()
        upd = sm.apply(
            PcUpd("pce-1", 1, ("R1", "R4", "R3"), seq=2, epoch=1)
        )
        self.assertTrue(upd.accepted)
        local = sm.apply(LocalConfigChange(1, path=("R1", "R9", "R3")))
        self.assertFalse(local.accepted)
        self.assertEqual(len(local.conflicts), 1)
        auth = local.authoritative[1]
        self.assertEqual(auth["path"], ["R1", "R4", "R3"])
        self.assertTrue(auth["delegated"])

    def test_local_change_applies_when_not_delegated(self):
        sm = PcepStateMachine()
        sm.apply(SessionUp("pce-1"))
        sm.apply(
            PcInitiate("pce-1", 2, "lsp-b", ("A", "B"), seq=1, epoch=1)
        )
        sm.apply(Delegate("pce-1", 2, delegate=False))
        sm.apply(ConfirmRouterState(2, ("A", "B"), AdminStatus.UP))
        res = sm.apply(LocalConfigChange(2, path=("A", "C", "B")))
        self.assertTrue(res.accepted)
        self.assertEqual(res.authoritative[2]["path"], ["A", "C", "B"])


class LateRequestTest(unittest.TestCase):
    """Stale PCUpd/PCInitiate must not roll a new LSP back to old paths."""

    def test_late_update_same_epoch_rejected(self):
        sm = make_machine_with_lsp()
        sm.apply(PcUpd("pce-1", 1, ("R1", "R4", "R3"), seq=5, epoch=1))
        late = sm.apply(PcUpd("pce-1", 1, ("R1", "R2", "R3"), seq=3, epoch=1))
        self.assertFalse(late.accepted)
        self.assertEqual(late.rejections[0].reason, "stale-request")
        self.assertEqual(
            late.authoritative[1]["path"], ["R1", "R4", "R3"]
        )

    def test_late_update_old_epoch_rejected_after_redelegation(self):
        sm = make_machine_with_lsp()
        sm.apply(PcUpd("pce-1", 1, ("R1", "R4", "R3"), seq=5, epoch=1))
        # revoke then re-delegate: epoch bumps to 2
        sm.apply(Delegate("pce-1", 1, delegate=False))
        sm.apply(ConfirmRouterState(1, ("R1", "R4", "R3"), AdminStatus.UP))
        sm.apply(Delegate("pce-1", 1, delegate=True, epoch=2))
        late = sm.apply(PcUpd("pce-1", 1, ("R1", "R2", "R3"), seq=99, epoch=1))
        self.assertFalse(late.accepted)
        self.assertEqual(late.rejections[0].reason, "stale-request")
        self.assertEqual(late.authoritative[1]["path"], ["R1", "R4", "R3"])

    def test_duplicate_seq_rejected(self):
        sm = make_machine_with_lsp()
        dup = sm.apply(PcUpd("pce-1", 1, ("R1", "R7", "R3"), seq=1, epoch=1))
        self.assertFalse(dup.accepted)
        self.assertEqual(dup.authoritative[1]["path"], ["R1", "R2", "R3"])


class SessionReconnectTest(unittest.TestCase):
    """Session restart orphans delegated LSPs but keeps their config."""

    def test_restart_orphans_lsps_and_rejects_updates(self):
        sm = make_machine_with_lsp()
        res = sm.apply(SessionRestart("pce-1", reason="tcp-reset"))
        self.assertEqual(res.authoritative[1]["status"], "orphaned")
        self.assertEqual(res.authoritative[1]["path"], ["R1", "R2", "R3"])
        upd = sm.apply(PcUpd("pce-1", 1, ("R1", "R5", "R3"), seq=2, epoch=1))
        self.assertFalse(upd.accepted)
        self.assertEqual(upd.rejections[0].reason, "session-not-operational")

    def test_reconnect_and_redelegate_bumps_epoch(self):
        sm = make_machine_with_lsp()
        sm.apply(SessionRestart("pce-1"))
        sm.apply(SessionUp("pce-1"))
        res = sm.apply(Delegate("pce-1", 1, delegate=True, epoch=2))
        self.assertTrue(res.accepted)
        auth = res.authoritative[1]
        self.assertEqual(auth["delegation_epoch"], 2)
        self.assertEqual(auth["status"], "delegated")
        upd = sm.apply(PcUpd("pce-1", 1, ("R1", "R6", "R3"), seq=1, epoch=2))
        self.assertTrue(upd.accepted)
        self.assertEqual(upd.authoritative[1]["path"], ["R1", "R6", "R3"])

    def test_session_state_transitions(self):
        sm = PcepStateMachine()
        sm.apply(SessionUp("s1"))
        self.assertEqual(sm.sessions["s1"], SessionState.OPERATIONAL)
        sm.apply(SessionRestart("s1"))
        self.assertEqual(sm.sessions["s1"], SessionState.RESTARTING)


class RevokeRaceTest(unittest.TestCase):
    """Delegation revoke must wait for router confirmation; in-flight
    updates during the pending window are refused."""

    def test_revoke_requires_router_confirmation(self):
        sm = make_machine_with_lsp()
        res = sm.apply(Delegate("pce-1", 1, delegate=False))
        self.assertTrue(res.accepted)
        self.assertEqual(res.authoritative[1]["status"], "revoke-pending")
        self.assertTrue(res.authoritative[1]["delegated"])
        done = sm.apply(
            ConfirmRouterState(1, ("R1", "R2", "R3"), AdminStatus.UP)
        )
        self.assertTrue(done.accepted)
        self.assertFalse(done.authoritative[1]["delegated"])
        self.assertEqual(done.authoritative[1]["status"], "up")

    def test_update_during_revoke_pending_rejected(self):
        sm = make_machine_with_lsp()
        sm.apply(Delegate("pce-1", 1, delegate=False))
        upd = sm.apply(PcUpd("pce-1", 1, ("R1", "R8", "R3"), seq=2, epoch=1))
        self.assertFalse(upd.accepted)
        self.assertEqual(upd.rejections[0].reason, "revoke-pending")
        self.assertEqual(upd.authoritative[1]["path"], ["R1", "R2", "R3"])

    def test_mismatched_router_state_blocks_revoke(self):
        sm = make_machine_with_lsp()
        sm.apply(Delegate("pce-1", 1, delegate=False))
        bad = sm.apply(
            ConfirmRouterState(1, ("R1", "R9", "R3"), AdminStatus.UP)
        )
        self.assertFalse(bad.accepted)
        self.assertEqual(bad.rejections[0].reason, "router-state-mismatch")
        self.assertEqual(bad.authoritative[1]["status"], "revoke-pending")
        good = sm.apply(
            ConfirmRouterState(1, ("R1", "R2", "R3"), AdminStatus.UP)
        )
        self.assertTrue(good.accepted)
        self.assertFalse(good.authoritative[1]["delegated"])

    def test_redelegate_during_revoke_pending_rejected(self):
        sm = make_machine_with_lsp()
        sm.apply(Delegate("pce-1", 1, delegate=False))
        res = sm.apply(Delegate("pce-1", 1, delegate=True, epoch=2))
        self.assertFalse(res.accepted)
        self.assertEqual(res.rejections[0].reason, "revoke-pending")

    def test_non_owner_cannot_revoke(self):
        sm = make_machine_with_lsp()
        sm.apply(SessionUp("pce-2"))
        res = sm.apply(Delegate("pce-2", 1, delegate=False))
        self.assertFalse(res.accepted)
        self.assertEqual(res.rejections[0].reason, "not-owner")


if __name__ == "__main__":
    unittest.main()
