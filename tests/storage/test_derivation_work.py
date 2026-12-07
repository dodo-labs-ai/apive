from dataclasses import replace
import pytest
from apive.storage.memory_records.derivation_work import DerivationWork
def test_corrupt_completed_result_and_manifest_are_rejected():
    work = DerivationWork.create("support_scan", {})
    with pytest.raises(ValueError, match="result mismatch"):
        DerivationWork.from_payload(
            replace(work, status="completed", result={"x": 1}, result_hash="wrong").to_payload()
        )
    with pytest.raises(ValueError, match="identity mismatch"):
        DerivationWork.from_payload(replace(work, manifest={"kind": "support_scan", "model": "changed"}).to_payload())


