"""Recovery planner: rebuild a consistent state after a restart.

The planner compares a *persisted snapshot* (what the controller last
knew to be authoritative) with the *observed* post-restart state (what
sessions/LSPs actually came back) and produces an ordered list of
resynchronisation actions, the set of conflicting LSPs and the reasons
any LSP cannot be resynchronised.

Resync ordering rules:

1. Re-establish sessions before touching any LSP.
2. Re-synchronise router state (request state reports) before
   re-delegating.
3. Re-delegate before re-applying updates — a PCUpd is only valid on an
   LSP delegated to the sending session.
4. LSPs are processed in ascending PLSP-ID order for determinism.
"""

import json
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class ResyncAction:
    order: int
    action: str  # session-up | state-sync | redelegate | reapply-update | fail
    plsp_id: Optional[int]
    detail: str


@dataclass
class RecoveryPlan:
    actions: List[ResyncAction] = field(default_factory=list)
    conflicting_lsps: List[int] = field(default_factory=list)
    failures: Dict[int, str] = field(default_factory=dict)

    def ordered_actions(self) -> List[ResyncAction]:
        return sorted(self.actions, key=lambda a: a.order)


class SnapshotStore:
    """JSON-file persistence for state machine snapshots."""

    def __init__(self, path: str) -> None:
        self.path = path

    def save(self, snapshot: dict) -> None:
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh, indent=2, sort_keys=True)

    def load(self) -> dict:
        with open(self.path, "r", encoding="utf-8") as fh:
            return json.load(fh)


class RecoveryPlanner:
    """Builds a :class:`RecoveryPlan` from a snapshot and live state."""

    def plan(self, snapshot: dict, observed: dict) -> RecoveryPlan:
        """``observed`` has the same shape as ``snapshot()`` output and
        describes what is actually present after the restart."""
        plan = RecoveryPlan()
        order = 0

        snap_sessions = snapshot.get("sessions", {})
        obs_sessions = observed.get("sessions", {})
        snap_lsps = snapshot.get("lsps", {})
        obs_lsps = observed.get("lsps", {})

        # 1. sessions that must come back before anything else
        needed_sessions = sorted(
            sid for sid, st in snap_sessions.items() if st == "operational"
        )
        back_sessions = set()
        for sid in needed_sessions:
            order += 1
            if obs_sessions.get(sid) == "operational":
                back_sessions.add(sid)
                plan.actions.append(
                    ResyncAction(order, "session-up", None,
                                 "session %s already operational" % sid)
                )
            else:
                plan.actions.append(
                    ResyncAction(order, "session-up", None,
                                 "re-establish session %s (currently down; "
                                 "dependent LSPs cannot resync yet)" % sid)
                )

        # 2. LSPs, in deterministic PLSP-ID order
        for key in sorted(snap_lsps, key=lambda k: int(k)):
            plsp_id = int(key)
            snap = snap_lsps[key]
            obs = obs_lsps.get(key)

            if obs is None:
                order += 1
                plan.actions.append(
                    ResyncAction(order, "state-sync", plsp_id,
                                 "LSP %d missing after restart; request "
                                 "state report from router" % plsp_id)
                )
                plan.failures[plsp_id] = "lsp-missing-after-restart"
                continue

            diverged = (
                list(snap["path"]) != list(obs["path"])
                or snap["admin_status"] != obs["admin_status"]
            )
            if diverged:
                plan.conflicting_lsps.append(plsp_id)
                order += 1
                plan.actions.append(
                    ResyncAction(
                        order, "state-sync", plsp_id,
                        "LSP %d diverged: snapshot path %s/%s vs observed "
                        "%s/%s; request fresh state report"
                        % (plsp_id, snap["path"], snap["admin_status"],
                           obs["path"], obs["admin_status"]))
                )

            if not snap["delegated"]:
                continue  # locally managed LSP: nothing to resync

            owner = snap["delegation_owner"]
            if owner not in back_sessions:
                plan.failures[plsp_id] = (
                    "delegation owner session %s not operational" % owner
                )
                order += 1
                plan.actions.append(
                    ResyncAction(order, "fail", plsp_id,
                                 "cannot re-delegate LSP %d: %s"
                                 % (plsp_id, plan.failures[plsp_id]))
                )
                continue

            order += 1
            plan.actions.append(
                ResyncAction(order, "redelegate", plsp_id,
                             "re-delegate LSP %d to session %s (epoch %d "
                             "-> %d)" % (plsp_id, owner,
                                         snap["delegation_epoch"],
                                         snap["delegation_epoch"] + 1))
            )
            if diverged:
                order += 1
                plan.actions.append(
                    ResyncAction(order, "reapply-update", plsp_id,
                                 "re-apply authoritative path %s/%s to "
                                 "LSP %d" % (snap["path"],
                                             snap["admin_status"], plsp_id))
                )

        # LSPs observed but unknown to the snapshot: report as conflicts
        for key in sorted(obs_lsps, key=lambda k: int(k)):
            if key not in snap_lsps:
                plsp_id = int(key)
                plan.conflicting_lsps.append(plsp_id)
                plan.failures[plsp_id] = "unknown-lsp-observed-after-restart"
                order += 1
                plan.actions.append(
                    ResyncAction(order, "fail", plsp_id,
                                 "observed LSP %d has no snapshot entry; "
                                 "manual reconciliation required" % plsp_id)
                )

        return plan
