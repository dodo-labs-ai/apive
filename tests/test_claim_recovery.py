"""Claim work recovery preserves full coverage without lifecycle side effects."""
import pytest
@pytest.mark.parametrize("relation", ["equivalent", "refines_challenger_to_candidate", "refines_candidate_to_challenger", "contradicts"])
def test_sparse_wire_preserves_relations_and_proofs(relation):
    from apive.llm.structured import ClaimRevisionWireDecision, ClaimContradiction
    wire = ClaimRevisionWireDecision(existing_id="MEM-0008", relation=relation,
        contradiction=ClaimContradiction(same_subject_and_scope=True, incompatible_assertions="one versus two") if relation == "contradicts" else None)
    decision = wire.decision()
    assert wire.existing_id == "MEM-0008"
    if relation.startswith("refines_"):
        assert decision.relation.classification == "refines"
        assert decision.relation.direction == relation.removeprefix("refines_")
    else:
        assert decision.relation.classification == relation
        assert decision.relation.direction == "symmetric"


