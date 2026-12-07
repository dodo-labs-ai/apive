from __future__ import annotations
import hashlib
from collections.abc import Mapping
import pytest
from apive.storage.memory_records.evaluation import (
    AgentEvaluationCase,
)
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


UPDATED_BODY = (
    "# Current rule\n\nUse the active extraction contract for recovery.\n\nRetry a failed batch once.\n"
)
class _AnswerExecutor:
    def __init__(self, memories: list[str], *, skipped_reading_groups: int = 0) -> None:
        self._memories = memories
        self._skipped = skipped_reading_groups

    async def execute(self, case: AgentEvaluationCase, _candidate: Mapping[str, object]) -> Mapping[str, object]:
        # Each Memory cites the case's first observation revision as a whole, as a valid answer does.
        revision = case.manifest["projection"]["observation_revisions"][0]
        content = str(revision["content"])
        selection = {
            "parts": [
                {
                    "role": "primary",
                    "kind": "text",
                    "raw_content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    "excerpt": content,
                    "presentation_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    "anchor": {
                        "observation_id": revision["observation_id"],
                        "observation_revision_id": revision["id"],
                        "kind": "text_range",
                        "range_start": 0,
                        "range_end": len(content),
                    },
                }
            ]
        }
        return {
            "case_kind": case.case_kind.value,
            "extraction": {
                "memories": [
                    {"content": memory, "resolved_evidence_selection": selection} for memory in self._memories
                ],
                "evidence_telemetry": {"skipped_reading_group_count": self._skipped},
            },
            "error_type": None,
        }


def _labels(report) -> dict[str, tuple[str, str]]:
    return {
        assessment.criterion: (str(assessment.label), assessment.reason_code)
        for assessment in report.assessments
        if assessment.annotator_kind == "code"
    }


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


def _projection_reading_an_image(payload: bytes):
    from datetime import datetime, timezone

    from apive.models import ContentItem, NormalizedContent, RawContent
    from apive.pipeline.source_projection_adapters import project_source_item
    from apive.sources.artifacts import StoredSourceArtifact

    item = ContentItem(
        item_id="confluence-123", title="Page", source_url="https://example.test/123",
        last_modified=datetime(2026, 7, 15, tzinfo=timezone.utc), version="1",
        extra={"page_id": "123", "space_key": "ENG"},
    )
    return project_source_item(
        source_id="src-1", source_type="confluence", run_id="run-image", item=item,
        raw=RawContent(item=item, body=b"<h1>Page</h1>", content_type="text/html"),
        normalized=NormalizedContent(item=item, markdown_body="# Page"),
        artifacts=(
            StoredSourceArtifact(
                id="artifact-diagram", provider_key="attachment-1", parent_observation_type="page_body",
                parent_provider_key="123:body", provider_revision="1", filename="diagram.png",
                media_type="image/png", size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
                uri="artifact://diagram-1.png", inference_eligible=True, inference_ineligible_reason=None,
            ),
        ),
    )


class _ArtifactStore:
    def __init__(self, stored: dict[str, bytes]) -> None:
        self.stored = stored

    def read_artifact(self, uri: str) -> bytes:
        return self.stored[uri]


