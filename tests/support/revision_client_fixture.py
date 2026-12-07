"""Reuse scenario judgments when exercising the current revision response contract.

These methods assemble fixture responses, not provider calls. Dedicated model
contract tests assert the actual single-call boundary and complete input shape.

Scenarios state their judgments through three optional hooks, each taking a
fixture prompt and returning one of the fixture models below:
``judge_support`` (does the current Source Unit still support an incumbent),
``select_support_evidence`` (which current Fragments carry that support) and
``prove_revisions`` (which REFINES pairs are eligible revisions).
``judge_change_impact`` labels one Change Impact work; it answers ``affected``
unless a scenario overrides it, so an exact Support is read like any other.
"""
from tests.support.evidence_display_fixture import (
    evidence_displays,
)
import json
from typing import Literal
from pydantic import BaseModel, Field
from tests.support.memory_schema_fixture import SameUnitRelationAssessment
class FixtureRelationDecision(SameUnitRelationAssessment):
    """One scenario relation for an application-issued pair slot.

    It becomes a Sparse Relation row, and its classification alone answers a
    pair review.
    """

    pair_index: int = Field(ge=0)


class FixtureRelationResponse(BaseModel):
    decisions: list[FixtureRelationDecision]


class FixtureSupport(BaseModel):
    """One scenario Support judgment before it is written as an ordered-reading wire row."""

    status: Literal["supported", "unsupported"]
    primary_ref: str | None = None
    required_refs: list[str] = Field(default_factory=list)


class SupportJudgment(BaseModel):
    supported: bool
    reason: str = ""


class SupportJudgments(BaseModel):
    decisions: list[SupportJudgment]


class RevisionProof(BaseModel):
    pair_index: int
    same_memory_identity: bool
    preserves_incumbent_truth: bool
    candidate_is_canonical_composite: bool
    reason: str = ""


class RevisionProofs(BaseModel):
    decisions: list[RevisionProof]


class RequiredSelection(BaseModel):
    selector: str
    evidence_ref: str


class EvidenceSelection(BaseModel):
    supported: bool
    reason: str = ""
    primary_ref: str | None = None
    required_evidence: list[RequiredSelection] = Field(default_factory=list)


def change_impact_payload(prompt):
    return json.loads(prompt.split("<change_impact>", 1)[1].split("</change_impact>", 1)[0])


def change_impact_response(prompt, judge=lambda work, payload: "affected"):
    """One Change Impact row per work, labelled by ``judge(work, payload)``."""
    from tests.support.memory_schema_fixture import ChangeImpactWireResponse

    payload = change_impact_payload(prompt)
    return ChangeImpactWireResponse.model_validate({"results": [
        {"work_id": work["work_id"], "impact": judge(work, payload)} for work in payload["works"]
    ]})


def catalog_payload(prompt):
    return json.loads(prompt.split("<claim_catalog>\n", 1)[1].split("\n</claim_catalog>", 1)[0])


def legacy_groups(prompt):
    data = catalog_payload(prompt)
    return [dict(challenger={"content": c["text"], "type": c["type"], "valid_from": c["valid_from"], "valid_until": c["valid_until"]},
        current_evidence=[data["evidence_catalog"][ref] for ref in c["evidence_refs"]],
        candidates=[dict(pair_index=i * len(data["existing_claims"]) + j, content=m["text"], type=m["type"],
            valid_from=m["valid_from"], valid_until=m["valid_until"])
            for j, m in enumerate(data["existing_claims"])]) for i, c in enumerate(data["new_claims"])]


def sparse_response(prompt, decisions):
    from tests.support.memory_schema_fixture import ClaimRevisionWireResponse
    data = catalog_payload(prompt)
    rows = [dict(candidate_id=c["id"], relations=[], uncertain_existing_ids=[]) for c in data["new_claims"]]
    count = len(data["existing_claims"])
    for d in decisions:
        i, j = divmod(d.pair_index, count)
        ref = data["existing_claims"][j]["id"]
        if d.status == "insufficient":
            rows[i]["uncertain_existing_ids"].append(ref)
        elif d.relation.classification != "unrelated":
            relation = d.relation
            rows[i]["relations"].append(dict(existing_id=ref,
                relation="refines_" + relation.direction if relation.classification == "refines" else relation.classification,
                reason=d.reason, revision_assessment=d.revision_assessment,
                contradiction=dict(same_subject_and_scope=relation.same_subject_and_scope,
                    incompatible_assertions=relation.incompatible_assertions) if relation.classification == "contradicts" else None))
    return ClaimRevisionWireResponse.model_validate(dict(results=rows))


def continued(work, support=(), opposing=()):
    """A wire row that keeps reading, adding the given witness refs."""
    return {"work_id": work["work_id"], "status": "continue",
            "witness_delta": {"support_witness_refs": list(support), "opposing_witness_refs": list(opposing)}}


def supported(work, primary, required=()):
    """A wire row that concludes supported with this selection."""
    return {"work_id": work["work_id"], "status": "supported", "primary_ref": primary, "required_refs": list(required), "evidence_displays": evidence_displays(primary, list(required))}


def unsupported(work):
    return {"work_id": work["work_id"], "status": "unsupported"}


def _source(group):
    """The request-local source alias of a supplied ref; carried and historical text have none."""
    return {"source": group.get("source") if group else None}


