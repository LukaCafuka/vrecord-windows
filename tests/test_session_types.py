from pathlib import Path

from app.session_types import (
    SessionOutcome,
    SessionResult,
    SessionState,
    SessionStats,
    SignalStatus,
)


def test_session_state_active_only_outside_idle() -> None:
    assert not SessionState.IDLE.active
    assert all(state.active for state in SessionState if state is not SessionState.IDLE)


def test_signal_starts_unknown() -> None:
    assert SessionStats().signal is SignalStatus.UNKNOWN


def test_qctools_graph_is_in_auxiliary_inventory() -> None:
    graph = Path("capture_QC_output_graphs.jpeg")
    result = SessionResult(
        SessionOutcome.SUCCESS,
        "complete",
        qctools_graph_path=graph,
    )

    assert graph in result.auxiliary_paths
