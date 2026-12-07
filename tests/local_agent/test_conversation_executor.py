"""The device executor asks the server what to collect, uploads only what the server lacks, and hands the attempt over."""
from __future__ import annotations
import pytest
from apive import main
from apive.local_agent.conversation_executor import (
    ConversationUploadError,
    RecordSchemaMismatch,
)
from apive.local_agent.runner import CloudJobLeaseLost
def test_a_record_schema_mismatch_fails_the_job_without_a_retry(monkeypatch):
    async def mismatched(job, payload, source_id, client, report_progress):
        raise RecordSchemaMismatch("local_agent_upgrade_required: this local daemon collects messages as teams-message:3")

    monkeypatch.setattr(main, "_collect_conversation_on_device", mismatched)

    class Client:
        target = main.build_target(origin="http://localhost:8000", edition="oss")

    result = main._run_cloud_teams_sync_job(
        {"job_id": "job-1", "attempt_count": 1, "operation": "teams_sync", "source_id": "src-teams", "payload": {}},
        Client(),
    )

    assert result["retryable"] is False
    assert result["error"].startswith("local_agent_upgrade_required: ")


def test_a_lease_the_server_no_longer_honours_ends_the_job(monkeypatch):
    async def refused(job, payload, source_id, client, report_progress):
        raise ConversationUploadError(
            "manifest upload", {"error": "Conflict", "status_code": 409, "detail": "local_agent_lease_not_current"}
        )

    monkeypatch.setattr(main, "_collect_conversation_on_device", refused)

    class Client:
        target = main.build_target(origin="http://localhost:8000", edition="oss")

    with pytest.raises(CloudJobLeaseLost):
        main._run_cloud_teams_sync_job(
            {"job_id": "job-1", "attempt_count": 1, "operation": "teams_sync", "source_id": "src-teams", "payload": {}},
            Client(),
        )


