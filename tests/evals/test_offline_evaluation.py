from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, timezone
import pytest
from apive.evals.agent_evaluation import AgentAssessment
from tests.support.memory_schema_fixture import OfflineSemanticJudgeResponse
from apive.storage.database import Database
from tests.support.llm_fixture import (
    FixtureBudgetClient,
)
class _FixedExecutor:
    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, case, candidate_manifest):
        self.calls += 1
        del candidate_manifest
        incumbent_id = str(case.manifest["incumbents"][0]["id"])
        return {
            "case_kind": case.case_kind.value,
            "operations": [
                {
                    "action": "noop",
                    "memory_id": incumbent_id,
                    "memory": None,
                    "reason_code": "bounded",
                }
            ],
            "outcomes": {incumbent_id: "kept"},
            "failure": None,
        }


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "offline-evaluation.db"))
    await database.connect()
    await database.upsert_source(
        id="src-teams",
        type="teams",
        name="Teams",
        config_json="{}",
        owner_user_id="owner-1",
        access_policy="workspace",
    )
    yield database
    await database.close()


@dataclass
class _SemanticJudgeClient(FixtureBudgetClient):
    models: list[str | None] = field(default_factory=list)

    async def judge_offline_semantics(self, prompt, *, model):
        self.models.append(model)
        return await self.call(prompt, model=model)


def _semantic_judge_client(**budget) -> _SemanticJudgeClient:
    return _SemanticJudgeClient(
        respond=lambda _prompt: OfflineSemanticJudgeResponse(
            verdict="criterion_satisfied",
            confidence="high",
        ),
        **budget,
    )


def test_non_human_assessment_rejects_human_review_provenance() -> None:
    with pytest.raises(ValueError, match="human-review provenance"):
        AgentAssessment(
            assessment_id="aas-code-with-policy",
            target_event_id=None,
            target_result_id="aeres-result",
            criterion="typed_output",
            status="completed",
            label="pass",
            reason_code="typed_output_valid",
            annotator_kind="code",
            evaluator_name="apive.deterministic.offline_contract",
            evaluator_version="1",
            content_policy_id="aep-policy",
            created_at=datetime.now(timezone.utc),
        )


def _reconciliation_manifest(**overrides: object) -> dict[str, object]:
    return {
        "new_extractions": [{"content": "Tracing starts with traceId and spanId.", "memory_type": "procedure"}],
        "incumbents": [
            {"id": "mem-a", "content": "Tracing starts with traceId.", "memory_type": "procedure"},
            {"id": "mem-b", "content": "Logs live in Kibana.", "memory_type": "fact"},
        ],
        "support_audits": [
            {"incumbent_id": "mem-a", "result": "supported", "reason": "still stated"},
            {"incumbent_id": "mem-b", "result": "unsupported"},
        ],
        "doc_type": "teams",
        **overrides,
    }


