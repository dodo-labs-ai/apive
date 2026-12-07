"""Actual client telemetry survives a failed mandatory reconciliation stage."""
from __future__ import annotations
from tests.storage.test_projected_lifecycle_integration import (
    db as db,
)
def test_lifecycle_binder_retains_optional_safe_diagnostics():
    from apive.evals.agent_evaluation import bind_source_lifecycle_outcome

    values = dict(
        source_id="src-1",
        source_type="jira",
        doc_id="jira-1",
        source_unit_id="unit-1",
        base_unit_revision_id=None,
        target_unit_revision_id="rev-1",
        projection_run_id="run-1",
        operation_input_hash="a" * 64,
        execution_owner_id="execution-1",
        outcome="failed",
        reason_code="relation_first_failed",
        attempt_count=1,
        duration_ms=10,
        incumbent_count=1,
        relation_pair_count=0,
        mutation_count=0,
        model_call_count=2,
    )
    legacy = bind_source_lifecycle_outcome(**values).event
    absent = bind_source_lifecycle_outcome(**values, operation=None, error_code=None, terminal_category=None).event
    assert legacy.payload_hash == absent.payload_hash
    diagnosed = bind_source_lifecycle_outcome(
        **values,
        operation="assess_revision_support",
        error_code="TimeoutError",
        terminal_category="provider_error",
    ).event
    assert diagnosed.event_id == legacy.event_id
    assert diagnosed.payload_hash != legacy.payload_hash
    assert diagnosed.operation == "assess_revision_support"
    assert diagnosed.error_code == "TimeoutError"
    assert diagnosed.terminal_category == "provider_error"


