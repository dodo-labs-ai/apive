from __future__ import annotations
import pytest
from apive.storage.memory_records.extraction import (
    PROJECTION_EXTRACTION_CONTRACT_VERSION,
)
from apive.storage.memory_records.source_derivation import (
    require_source_derivation_ready_for_commit,
)
from apive.storage.database import Database
@pytest.fixture
async def db(tmp_path) -> Database:
    database = Database(str(tmp_path / "extraction-contract.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


@pytest.mark.parametrize("status,version,reason,ready", (
    ("completed", PROJECTION_EXTRACTION_CONTRACT_VERSION, None, True),
    ("completed", PROJECTION_EXTRACTION_CONTRACT_VERSION, "EXTRACTION_INPUT_CAPACITY_EXCEEDED", False),
    ("completed", "projection-extraction-v12", None, False),
    ("retryable_failure", PROJECTION_EXTRACTION_CONTRACT_VERSION, None, False),
    ("pending", PROJECTION_EXTRACTION_CONTRACT_VERSION, None, False),
    ("applied", "projection-extraction-v12", None, True),
))
def test_derivation_commit_readiness_distinguishes_failed_or_old_work_from_applied_history(status, version, reason, ready):
    if ready:
        require_source_derivation_ready_for_commit(status=status, extraction_contract_version=version, terminal_reason_code=reason)
    else:
        with pytest.raises(ValueError, match="not ready for lifecycle commit"):
            require_source_derivation_ready_for_commit(status=status, extraction_contract_version=version, terminal_reason_code=reason)


