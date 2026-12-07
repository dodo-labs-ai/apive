from __future__ import annotations
import pytest
from apive.evals.offline_run import render_report_markdown, report_verdict, wait_for_report
from apive.storage.database import Database
SOURCE_ID = "src-quality"
DOC_ID = "doc-v9-recovery"
ACTOR = "dev"
CANDIDATE = {
    "code_revision": "abc123",
    "prompt_hash": "a" * 64,
    "schema_version": "schema-v1",
    "contract_version": "extraction-v1",
    "model": "fixed",
    "replay_harness_version": "1",
}
RUBRIC = {"expectations": ["A memory states that recovery uses the active extraction contract."]}
@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "quality.db"))
    await database.connect()
    yield database
    await database.close()






def _report(verdict: str, *, state: str = "completed", assessments=(), results=()) -> dict:
    return {
        "run": {"run_id": "aer-1", "cohort_id": "aeo-1", "candidate_manifest": {"code_revision": "1.0", "model": "m"}},
        "execution": {"state": state},
        "summary": {"verdict": verdict, "completed_result_count": len(results), "error_result_count": 0},
        "results": list(results),
        "assessments": list(assessments),
    }


def test_waiting_reads_the_report_until_the_run_finishes_or_the_timeout_passes() -> None:
    # Every result is in before the last one is judged, so the verdict alone does not end the wait.
    reads = iter([_report("pending", state="queued"), _report("pass", state="leased"), _report("pass")])
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    finished = wait_for_report(lambda: next(reads), timeout_s=60, poll_s=10, sleep=sleep, clock=lambda: now[0])
    stuck = wait_for_report(
        lambda: _report("pending", state="queued"), timeout_s=25, poll_s=10, sleep=sleep, clock=lambda: now[0],
    )

    assert report_verdict(finished) == "pass"
    assert stuck is None
    assert report_verdict(_report("pending", state="failed")) == "fail"


def test_the_summary_counts_checks_and_lists_what_did_not_pass() -> None:
    report = _report(
        "fail",
        results=[{"result_id": "r1", "case_id": "aec-1", "status": "completed"}],
        assessments=[
            {"annotator_kind": "code", "criterion": "reading_group_coverage", "label": "fail",
             "reason_code": "reading_groups_skipped:2", "target_result_id": "r1"},
            {"annotator_kind": "code", "criterion": "typed_output", "label": "pass",
             "reason_code": "typed_output_valid", "target_result_id": "r1"},
            {"annotator_kind": "code", "criterion": "candidate_execution", "label": "needs_review",
             "reason_code": "candidate_artifact_unavailable", "target_result_id": "r1"},
        ],
    )

    summary = render_report_markdown(report)

    assert "- Verdict: **fail**" in summary
    assert "| reading_group_coverage | 0 | 1 | 0 |" in summary
    assert "| typed_output | 1 | 0 | 0 |" in summary
    # A check waiting for a person's review is counted as undecided.
    assert "| candidate_execution | 0 | 0 | 1 |" in summary
    assert "| `aec-1` | reading_group_coverage | fail: reading_groups_skipped:2 |" in summary






