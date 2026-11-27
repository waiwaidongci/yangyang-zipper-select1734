from src.domain.gauge_release import GaugeReleaseWorkflow, evaluate_batch


STANDARDS = [
    {"standard_id": "S1", "reading": 0.0, "reference_value": 0.0, "tolerance": 1.0},
    {"standard_id": "S2", "reading": 10.0, "reference_value": 100.0, "tolerance": 1.0},
]
PIECES = [
    {"id": "P1", "reading": 10.5},
    {"id": "P2", "reading": 10.7},
    {"id": "P3", "reading": 11.0},
]


def test_all_counts_within_limit_releases():
    result = evaluate_batch(STANDARDS, PIECES, 108, 2)
    assert result["feasible"] is True
    assert result["count_range"] == [1, 2]
    assert str(result["decision"]) == "release"
    assert result["release"] is True


def test_all_counts_exceed_limit_returns():
    result = evaluate_batch(STANDARDS, PIECES, 108, 0)
    assert result["count_range"] == [1, 2]
    assert str(result["decision"]) in {"return", "reject", "退回"}
    assert result["returned"] is True


def test_straddled_limit_requires_standard_retest():
    result = evaluate_batch(STANDARDS, PIECES, 108, 1)
    assert result["count_range"] == [1, 2]
    assert str(result["decision"]) == "retest_standards"
    assert result["retest_standards"] is True


def test_empty_tolerance_intersection_requires_retest():
    standards = [
        {"reading": 0, "reference_value": 0, "tolerance": 0.1},
        {"reading": 0, "reference_value": 5, "tolerance": 0.1},
    ]
    result = evaluate_batch(standards, [{"reading": 1}], 10, 0)
    assert result["feasible"] is False
    assert str(result["decision"]) == "retest_standards"


def test_late_correction_suspends_coalesces_recalculation_and_keeps_certificate():
    workflow = GaugeReleaseWorkflow()
    for standard in STANDARDS:
        workflow.add_standard({"gauge_id": "G1", "calibration_period": "C1", **standard})
    workflow.register_batch({
        "batch_id": "B-1",
        "gauge_id": "G1",
        "calibration_period": "C1",
        "pieces": PIECES,
        "strength_line": 108,
        "below_limit": 2,
        "measurement_start": "2026-11-01",
        "measurement_end": "2026-11-02",
    })
    released = workflow.release_batch("B-1", idempotency_key="request-1")
    assert str(released["decision"]) == "release"
    certificate_id = released["certificate"]["certificate_id"]

    replay = workflow.issue_certificate("B-1", idempotency_key="request-1")
    assert replay["certificate_id"] == certificate_id
    assert replay["replayed"] is True
    assert len(workflow.list_certificates("B-1")) == 1

    correction = workflow.submit_correction({
        "gauge_id": "G1",
        "calibration_period": "C1",
        "standard_id": "S2",
        "revision": 2,
        "reading": 10.0,
        "reference_value": 103.0,
        "tolerance": 0.5,
    })
    assert correction["affected_batches"] == ["B-1"]
    assert workflow.get_batch("B-1")["usage_status"] == "suspended"

    token = workflow.begin_recalculation("B-1")
    workflow.submit_correction({
        "gauge_id": "G1",
        "calibration_period": "C1",
        "standard_id": "S2",
        "revision": 3,
        "reading": 10.0,
        "reference_value": 99.0,
        "tolerance": 0.8,
    })
    stale = workflow.complete_recalculation("B-1", token)
    assert stale["status"] == "stale"
    assert workflow.get_batch("B-1")["usage_status"] == "suspended"

    latest = workflow.recalculate_batch("B-1")
    assert latest["status"] == "latest"
    assert str(latest["decision"]) == "retest_standards"
    assert len(workflow.list_certificates("B-1")) == 1
    assert workflow.get_certificate(certificate_id)["certificate_id"] == certificate_id
