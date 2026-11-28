"""PCEP LSP delegation state machine.

The machine consumes the events defined in :mod:`pcep.messages` one at a
time and, for every step, emits the *authoritative configuration* — the
configuration the router is expected to run after that step.

Core invariants enforced here:

1. **Stale requests never win.** A PCInitiate/PCUpd whose ``epoch`` is
   older than the LSP's current delegation epoch, or whose ``seq`` is not
   newer than the last applied one, is rejected and cannot roll the LSP
   back to an old path.
2. **Delegation revoke is two-phase.** Returning delegation only moves
   the LSP to ``REVOKE_PENDING``; the revoke completes solely after the
   router confirms (via :class:`ConfirmRouterState`) that it runs the
   last authoritative configuration. Updates are refused while pending.
3. **Local changes on a delegated LSP are conflicts.** The delegated PCE
   stays authoritative; the divergence is reported as a conflict so the
   recovery planner can resynchronise.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple

from .messages import (
    AdminStatus,
    ConfirmRouterState,
    Delegate,
    LocalConfigChange,
    Path,
    PcError,
    PcInitiate,
    PcUpd,
    SessionRestart,
    SessionUp,
)


class SessionState(Enum):
    CLOSED = "closed"
    OPERATIONAL = "operational"
    RESTARTING = "restarting"


class LspStatus(Enum):
    DOWN = "down"
    UP = "up"
    DELEGATED = "delegated"
    REVOKE_PENDING = "revoke-pending"
    ORPHANED = "orphaned"  # delegation owner session is down


@dataclass
class LspRecord:
    """Per-LSP authoritative state."""

    plsp_id: int
    lsp_id: str
    path: Path = ()
    admin_status: AdminStatus = AdminStatus.DOWN
    status: LspStatus = LspStatus.DOWN
    delegated: bool = False
    delegation_owner: Optional[str] = None
    delegation_epoch: int = 0
    last_applied_seq: int = -1
    conflicts: List[str] = field(default_factory=list)

    def authoritative_config(self) -> dict:
        return {
            "plsp_id": self.plsp_id,
            "lsp_id": self.lsp_id,
            "path": list(self.path),
            "admin_status": self.admin_status.value,
            "status": self.status.value,
            "delegated": self.delegated,
            "delegation_owner": self.delegation_owner,
            "delegation_epoch": self.delegation_epoch,
            "last_applied_seq": self.last_applied_seq,
        }


@dataclass
class Rejection:
    reason: str
    detail: str


@dataclass
class StepResult:
    """Outcome of processing a single event."""

    accepted: bool
    event: object
    authoritative: Dict[int, dict] = field(default_factory=dict)
    rejections: List[Rejection] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


class PcepStateMachine:
    """Drives sessions and LSPs through the delegation lifecycle."""

    def __init__(self) -> None:
        self.sessions: Dict[str, SessionState] = {}
        self.lsps: Dict[int, LspRecord] = {}
        self.errors: List[PcError] = []

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    def apply(self, event: object) -> StepResult:
        handler = {
            SessionUp: self._on_session_up,
            SessionRestart: self._on_session_restart,
            PcInitiate: self._on_pc_initiate,
            PcUpd: self._on_pc_upd,
            LocalConfigChange: self._on_local_change,
            Delegate: self._on_delegate,
            ConfirmRouterState: self._on_confirm_router_state,
            PcError: self._on_pc_error,
        }.get(type(event))
        if handler is None:
            raise TypeError("unsupported event: %r" % (event,))
        result = handler(event)
        result.authoritative = {
            plsp_id: lsp.authoritative_config()
            for plsp_id, lsp in sorted(self.lsps.items())
        }
        return result

    def snapshot(self) -> dict:
        """Serializable snapshot of everything the recovery planner needs."""
        return {
            "sessions": {sid: st.value for sid, st in self.sessions.items()},
            "lsps": {
                str(plsp_id): lsp.authoritative_config()
                for plsp_id, lsp in self.lsps.items()
            },
        }

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _reject(self, result: StepResult, reason: str, detail: str) -> StepResult:
        result.accepted = False
        result.rejections.append(Rejection(reason=reason, detail=detail))
        return result

    def _session_operational(self, session_id: str) -> bool:
        return self.sessions.get(session_id) == SessionState.OPERATIONAL

    def _check_fresh(self, lsp: LspRecord, epoch: int, seq: int) -> Optional[str]:
        """Return a rejection reason if (epoch, seq) is stale, else None."""
        if epoch < lsp.delegation_epoch:
            return (
                "stale epoch %d < current delegation epoch %d"
                % (epoch, lsp.delegation_epoch)
            )
        if epoch == lsp.delegation_epoch and seq <= lsp.last_applied_seq:
            return (
                "stale seq %d <= last applied seq %d in epoch %d"
                % (seq, lsp.last_applied_seq, epoch)
            )
        return None

    # ------------------------------------------------------------------
    # session events
    # ------------------------------------------------------------------
    def _on_session_up(self, event: SessionUp) -> StepResult:
        self.sessions[event.session_id] = SessionState.OPERATIONAL
        return StepResult(
            accepted=True,
            event=event,
            notes=["session %s operational" % event.session_id],
        )

    def _on_session_restart(self, event: SessionRestart) -> StepResult:
        result = StepResult(accepted=True, event=event)
        self.sessions[event.session_id] = SessionState.RESTARTING
        for lsp in self.lsps.values():
            if lsp.delegated and lsp.delegation_owner == event.session_id:
                lsp.status = LspStatus.ORPHANED
                result.notes.append(
                    "LSP %d orphaned: owner session %s restarted (%s); "
                    "last authoritative config retained"
                    % (lsp.plsp_id, event.session_id, event.reason)
                )
        return result

    # ------------------------------------------------------------------
    # PCE-originated events
    # ------------------------------------------------------------------
    def _on_pc_initiate(self, event: PcInitiate) -> StepResult:
        result = StepResult(accepted=True, event=event)
        if not self._session_operational(event.session_id):
            return self._reject(
                result, "session-not-operational",
                "session %s is not operational" % event.session_id,
            )
        existing = self.lsps.get(event.plsp_id)
        if existing is not None:
            stale = self._check_fresh(existing, event.epoch, event.seq)
            if stale:
                return self._reject(result, "stale-request", stale)
            if existing.delegated and existing.delegation_owner != event.session_id:
                return self._reject(
                    result, "delegation-conflict",
                    "LSP %d already delegated to session %s"
                    % (event.plsp_id, existing.delegation_owner),
                )
        lsp = existing or LspRecord(plsp_id=event.plsp_id, lsp_id=event.lsp_id)
        lsp.lsp_id = event.lsp_id
        lsp.path = tuple(event.path)
        lsp.admin_status = event.admin_status
        lsp.delegated = True
        lsp.delegation_owner = event.session_id
        lsp.delegation_epoch = max(event.epoch, lsp.delegation_epoch)
        lsp.last_applied_seq = event.seq
        lsp.status = (
            LspStatus.DELEGATED
            if event.admin_status == AdminStatus.UP
            else LspStatus.DOWN
        )
        self.lsps[event.plsp_id] = lsp
        result.notes.append(
            "LSP %d instantiated by %s with path %s"
            % (event.plsp_id, event.session_id, list(event.path))
        )
        return result

    def _on_pc_upd(self, event: PcUpd) -> StepResult:
        result = StepResult(accepted=True, event=event)
        if not self._session_operational(event.session_id):
            return self._reject(
                result, "session-not-operational",
                "session %s is not operational" % event.session_id,
            )
        lsp = self.lsps.get(event.plsp_id)
        if lsp is None:
            return self._reject(
                result, "unknown-lsp",
                "no LSP with PLSP-ID %d" % event.plsp_id,
            )
        if not lsp.delegated or lsp.delegation_owner != event.session_id:
            return self._reject(
                result, "not-delegated",
                "LSP %d is not delegated to session %s"
                % (event.plsp_id, event.session_id),
            )
        if lsp.status == LspStatus.REVOKE_PENDING:
            return self._reject(
                result, "revoke-pending",
                "LSP %d delegation revoke in progress; updates refused"
                % event.plsp_id,
            )
        stale = self._check_fresh(lsp, event.epoch, event.seq)
        if stale:
            return self._reject(result, "stale-request", stale)
        lsp.path = tuple(event.path)
        if event.admin_status is not None:
            lsp.admin_status = event.admin_status
        lsp.last_applied_seq = event.seq
        lsp.status = (
            LspStatus.DELEGATED
            if lsp.admin_status == AdminStatus.UP
            else LspStatus.DOWN
        )
        result.notes.append(
            "LSP %d updated to path %s (epoch %d seq %d)"
            % (event.plsp_id, list(event.path), event.epoch, event.seq)
        )
        return result

    # ------------------------------------------------------------------
    # router-originated events
    # ------------------------------------------------------------------
    def _on_local_change(self, event: LocalConfigChange) -> StepResult:
        result = StepResult(accepted=True, event=event)
        lsp = self.lsps.get(event.plsp_id)
        if lsp is None:
            return self._reject(
                result, "unknown-lsp",
                "no LSP with PLSP-ID %d" % event.plsp_id,
            )
        if lsp.delegated:
            conflict = (
                "local config change on delegated LSP %d ignored; "
                "PCE session %s remains authoritative"
                % (event.plsp_id, lsp.delegation_owner)
            )
            lsp.conflicts.append(conflict)
            result.conflicts.append(conflict)
            result.accepted = False
            return result
        if event.path is not None:
            lsp.path = tuple(event.path)
        if event.admin_status is not None:
            lsp.admin_status = event.admin_status
        lsp.status = (
            LspStatus.UP if lsp.admin_status == AdminStatus.UP else LspStatus.DOWN
        )
        result.notes.append("local config applied to LSP %d" % event.plsp_id)
        return result

    def _on_delegate(self, event: Delegate) -> StepResult:
        result = StepResult(accepted=True, event=event)
        lsp = self.lsps.get(event.plsp_id)
        if lsp is None:
            return self._reject(
                result, "unknown-lsp",
                "no LSP with PLSP-ID %d" % event.plsp_id,
            )
        if event.delegate:
            if not self._session_operational(event.session_id):
                return self._reject(
                    result, "session-not-operational",
                    "session %s is not operational" % event.session_id,
                )
            if lsp.status == LspStatus.REVOKE_PENDING:
                return self._reject(
                    result, "revoke-pending",
                    "LSP %d revoke in progress; re-delegation refused until "
                    "router state is confirmed" % event.plsp_id,
                )
            lsp.delegated = True
            lsp.delegation_owner = event.session_id
            lsp.delegation_epoch = max(event.epoch, lsp.delegation_epoch + 1)
            lsp.last_applied_seq = -1
            lsp.status = (
                LspStatus.DELEGATED
                if lsp.admin_status == AdminStatus.UP
                else LspStatus.DOWN
            )
            result.notes.append(
                "LSP %d delegated to %s (new epoch %d)"
                % (event.plsp_id, event.session_id, lsp.delegation_epoch)
            )
            return result
        # delegation return requested -> two-phase revoke
        if not lsp.delegated:
            result.notes.append("LSP %d already not delegated" % event.plsp_id)
            return result
        if lsp.delegation_owner != event.session_id:
            return self._reject(
                result, "not-owner",
                "session %s does not own delegation of LSP %d"
                % (event.session_id, event.plsp_id),
            )
        lsp.status = LspStatus.REVOKE_PENDING
        result.notes.append(
            "LSP %d revoke pending: waiting for router state confirmation "
            "before dropping delegation" % event.plsp_id
        )
        return result

    def _on_confirm_router_state(self, event: ConfirmRouterState) -> StepResult:
        result = StepResult(accepted=True, event=event)
        lsp = self.lsps.get(event.plsp_id)
        if lsp is None:
            return self._reject(
                result, "unknown-lsp",
                "no LSP with PLSP-ID %d" % event.plsp_id,
            )
        if lsp.status != LspStatus.REVOKE_PENDING:
            result.notes.append(
                "router state for LSP %d noted (no revoke pending)"
                % event.plsp_id
            )
            return result
        if tuple(event.path) != lsp.path or event.admin_status != lsp.admin_status:
            return self._reject(
                result, "router-state-mismatch",
                "router runs path %s/%s but authoritative config is %s/%s; "
                "revoke stays pending"
                % (
                    list(event.path), event.admin_status.value,
                    list(lsp.path), lsp.admin_status.value,
                ),
            )
        lsp.delegated = False
        lsp.delegation_owner = None
        lsp.status = (
            LspStatus.UP if lsp.admin_status == AdminStatus.UP else LspStatus.DOWN
        )
        result.notes.append(
            "LSP %d delegation revoked after router confirmation; "
            "router keeps last authoritative config" % event.plsp_id
        )
        return result

    def _on_pc_error(self, event: PcError) -> StepResult:
        self.errors.append(event)
        return StepResult(
            accepted=True,
            event=event,
            notes=[
                "PCErr %s/%s on session %s (PLSP-ID %s)"
                % (
                    event.error_type,
                    event.error_value,
                    event.session_id,
                    event.plsp_id,
                )
            ],
        )
