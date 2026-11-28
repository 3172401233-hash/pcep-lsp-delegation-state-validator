"""Event / message model for the simulated PCEP state machine.

Every input to the state machine is one of these dataclasses. Ordering
information (``epoch`` + ``seq``) is carried explicitly so the state
machine can detect stale (late-arriving) requests:

* ``epoch`` identifies a delegation generation. Each time delegation of
  an LSP is (re)granted to a PCE session the epoch is bumped, so any
  message still carrying an older epoch belongs to a previous delegation
  and must never overwrite newer state.
* ``seq`` is a monotonically increasing sequence number within an epoch.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Tuple


class AdminStatus(Enum):
    UP = "up"
    DOWN = "down"


Path = Tuple[str, ...]


@dataclass(frozen=True)
class SessionUp:
    """The PCEP session reached OPERATIONAL state."""

    session_id: str


@dataclass(frozen=True)
class SessionRestart:
    """The session went down / restarted (TCP loss, PCE restart, ...)."""

    session_id: str
    reason: str = "restart"


@dataclass(frozen=True)
class PcInitiate:
    """PCE asks the router to instantiate a new LSP (delegated to it)."""

    session_id: str
    plsp_id: int
    lsp_id: str
    path: Path
    admin_status: AdminStatus = AdminStatus.UP
    seq: int = 0
    epoch: int = 0


@dataclass(frozen=True)
class PcUpd:
    """PCE updates an existing delegated LSP."""

    session_id: str
    plsp_id: int
    path: Path
    admin_status: Optional[AdminStatus] = None
    seq: int = 0
    epoch: int = 0


@dataclass(frozen=True)
class LocalConfigChange:
    """The router's local configuration changed for an LSP."""

    plsp_id: int
    path: Optional[Path] = None
    admin_status: Optional[AdminStatus] = None


@dataclass(frozen=True)
class Delegate:
    """Grant (``delegate=True``) or return (``False``) delegation.

    Returning delegation through this event is only a *request*: the
    state machine moves the LSP to REVOKE_PENDING and waits for a
    matching :class:`ConfirmRouterState` before actually revoking.
    """

    session_id: str
    plsp_id: int
    delegate: bool
    epoch: int = 0


@dataclass(frozen=True)
class ConfirmRouterState:
    """Router-confirmed state (models a PCRpt state report)."""

    plsp_id: int
    path: Path
    admin_status: AdminStatus


@dataclass(frozen=True)
class PcError:
    """A PCErr received for a session or a specific LSP."""

    session_id: str
    error_type: str
    error_value: str
    plsp_id: Optional[int] = None
