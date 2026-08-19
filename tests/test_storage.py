from app.storage import (
    GIB,
    QCTOOLS_GRAPH_ALLOWANCE_BYTES,
    estimate_auxiliary_bytes,
    estimate_uncompressed_bytes,
)


def test_pal_uncompressed_estimate_is_nonzero_and_scales_with_duration() -> None:
    ten_seconds = estimate_uncompressed_bytes(
        display_mode="PAL", bit_depth="8 bit", duration_seconds=10
    )
    twenty_seconds = estimate_uncompressed_bytes(
        display_mode="PAL", bit_depth="8 bit", duration_seconds=20
    )
    assert 0 < ten_seconds < GIB
    assert twenty_seconds == ten_seconds * 2


def test_v210_estimate_exceeds_uyvy_for_same_capture() -> None:
    uyvy = estimate_uncompressed_bytes(
        display_mode="PAL", bit_depth="8 bit", duration_seconds=60
    )
    v210 = estimate_uncompressed_bytes(
        display_mode="PAL", bit_depth="10 bit", duration_seconds=60
    )
    assert v210 > uyvy


def test_qctools_storage_includes_fixed_qc_graph_allowance() -> None:
    assert estimate_auxiliary_bytes(
        duration_seconds=0,
        qctools=True,
    ) == QCTOOLS_GRAPH_ALLOWANCE_BYTES
    without_qc = estimate_auxiliary_bytes(duration_seconds=60, qctools=False)
    with_qc = estimate_auxiliary_bytes(duration_seconds=60, qctools=True)
    assert with_qc >= without_qc + QCTOOLS_GRAPH_ALLOWANCE_BYTES
