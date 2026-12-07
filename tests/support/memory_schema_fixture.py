"""Realistic schemas for the structured client tests.

A copy of the Memory module's structured-output schemas and calls, which live
in Apive Cloud (ADR 0062). The core client answers any schema through
``answer_schema``; these tests use the Memory module's schemas as the shapes a
module really asks for, so changes to the client keep working with them.
"""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from apive.llm.structured import LiteLlmStructuredClient, StructuredImageInputs, StructuredResponseModel


_PRIMARY_REF_DESCRIPTION = (
    "Exactly one authentic readable reference copied unchanged from primary_candidates, "
    "directly supporting the central conclusion; it need not alone prove every clause. "
    "Never select from required_only_candidates."
)
_REQUIRED_REFS_DESCRIPTION = (
    "After settling final content and metadata, select confident additional contribution "
    "beyond Primary, other selected refs and source-proven included interpretation. "
    "A duplicate-free list copied unchanged from primary_candidates or required_only_candidates; "
    "do not repeat primary_ref. Another occurrence or containing alternative is not "
    "automatically additional contribution. Related-ref recall is best effort; [] is valid."
)


class EvidenceDisplay(StructuredResponseModel):
    """Readable presentation of one selected source block; never source authority."""

    model_config = ConfigDict(extra="forbid")
    ref: str = Field(min_length=1, description="Copy one selected Primary or Required ref unchanged.")
    text: str = Field(min_length=1, description=(
        "Faithful focused restatement of this ref's source view in its source language. "
        "Preserve material conditions, negation, scope, order, modality and uncertainty. "
        "Omit unrelated material and formatting; do not import facts from another ref."
    ))


def validate_evidence_displays(primary_ref, required_refs, displays):
    selected = [primary_ref, *required_refs]
    actual = [display.ref for display in displays]
    if len(actual) != len(set(selected)) or len(set(actual)) != len(actual) or set(actual) != set(selected):
        raise ValueError("evidence_displays must account for each selected ref exactly once")


class ProjectionFragmentMemoryCandidate(StructuredResponseModel):
    """One extracted claim with catalog-local selectors and no authority fields."""

    model_config = ConfigDict(extra="forbid")

    primary_ref: str = Field(description=_PRIMARY_REF_DESCRIPTION)
    content: str = Field(min_length=1, description=(
        "One independently useful standalone claim retaining authored scope, conditions, "
        "exceptions, branch precedence, order, modality and historical/supersession boundaries. "
        "Other Memories or citations cannot supply missing qualifications."
    ))
    memory_type: Literal["fact", "decision", "convention", "procedure"]
    entity_refs: list[str] = Field(default_factory=list, description=(
        "Explicitly authored entities associated with this claim; supported aliases are allowed. "
        "A name elsewhere in the source alone does not establish that association."
    ))
    valid_from: str | None = Field(default=None, description=(
        "YYYY-MM-DD or null: authored start of effectiveness for the whole claim. "
        "A proposal, report, update or observed-event date alone is not an effective boundary."
    ))
    valid_until: str | None = Field(default=None, description=(
        "YYYY-MM-DD or null: authored end of effectiveness for the whole claim. "
        "Do not infer it merely from a proposal, report, update or observed-event date."
    ))
    # Keep the transport schema structural.  Membership and role are
    # catalog-local facts, so malformed or stale string selectors are rejected
    # candidate-by-candidate by the catalog resolver. Any unresolved candidate
    # fails the complete derivation; resolved siblings are not partially published.
    required_refs: list[str] = Field(
        default_factory=list,
        description=_REQUIRED_REFS_DESCRIPTION,
    )
    evidence_displays: list[EvidenceDisplay] = Field(description=(
        "Exactly one focused evidence text per selected Primary and Required ref; "
        "no additional, duplicate or missing refs. These texts do not replace source evidence."
    ))

    @model_validator(mode="after")
    def validate_displays(self):
        validate_evidence_displays(self.primary_ref, self.required_refs, self.evidence_displays)
        return self

class ProjectionFragmentMemoryExtractionResponse(StructuredResponseModel):
    """Claim Extraction response containing model judgments only."""

    model_config = ConfigDict(extra="forbid")

    memories: list[ProjectionFragmentMemoryCandidate]


CANDIDATE_REF_PATTERN = r"^CND-[0-9]{4}$"


class CandidateAdmissionDecision(StructuredResponseModel):
    """One admission judgment for the Candidate it names."""

    model_config = ConfigDict(extra="forbid")

    candidate_id: str = Field(pattern=CANDIDATE_REF_PATTERN)
    verdict: Literal["ADMITTED", "REJECTED"]
    reject_reason: Literal["low_value"] | None = Field(default=None, description=(
        "Required for REJECTED and null for ADMITTED: low_value when the claim is not "
        "worth remembering by the Value definition."))
    duplicate_of: list[Annotated[str, Field(pattern=CANDIDATE_REF_PATTERN)]] = Field(
        default_factory=list, description=(
            "IDs from round_claims, other than this Candidate, that state the same knowledge."))

    def row_error(self) -> str | None:
        """This decision's meaning rule; None when it holds."""

        if (self.verdict == "REJECTED") != (self.reject_reason is not None):
            return "REJECTED requires reject_reason and ADMITTED must not have one"
        if self.candidate_id in self.duplicate_of or len(set(self.duplicate_of)) != len(self.duplicate_of):
            return "duplicate_of must name other Candidates once each"
        return None


class CandidateAdmissionResponse(StructuredResponseModel):
    """Exactly one decision for every Candidate in an admission request."""

    model_config = ConfigDict(extra="forbid")
    direct_answer = True

    decisions: list[CandidateAdmissionDecision]


class SameUnitRelationAssessment(StructuredResponseModel):
    """A semantic relationship with its applicable direction and conflict proof."""

    model_config = ConfigDict(extra="ignore")

    classification: Literal["equivalent", "refines", "contradicts", "unrelated"]
    direction: Literal[
        "symmetric",
        "challenger_to_candidate",
        "candidate_to_challenger",
    ]
    same_subject_and_scope: bool
    incompatible_assertions: str = Field(max_length=1000)
    reason: str = Field(default="", max_length=1000)

    def row_error(self) -> str | None:
        """This relationship's meaning rule, its direction and its conflict proof; None when it holds."""

        directional = self.classification == "refines"
        if directional == (self.direction == "symmetric"):
            return "REFINES must be directional and other relations symmetric"
        incompatible = self.incompatible_assertions.strip()
        if self.classification == "contradicts":
            if not self.same_subject_and_scope:
                return "CONTRADICTS requires the same subject and scope"
            if not incompatible:
                return "CONTRADICTS requires the incompatible assertions"
        elif incompatible:
            return "only CONTRADICTS may provide incompatible assertions"
        return None


class SameUnitPairDecision(StructuredResponseModel):
    """One same-Unit relation label for one application-issued pair slot."""

    model_config = ConfigDict(extra="ignore")

    pair_index: int = Field(ge=0)
    classification: Literal["equivalent", "refines", "contradicts", "unrelated"]


class SameUnitPairResponse(StructuredResponseModel):
    """Schema for a complete batch of exact Memory-pair decisions."""
    operation_name: ClassVar[str] = "memory_relation"

    model_config = ConfigDict(extra="ignore")
    direct_answer = True

    decisions: list[SameUnitPairDecision]


class RefinementVerificationDecision(StructuredResponseModel):
    """Whether the refinement in one application-issued pair slot states every fact of the old claim."""

    model_config = ConfigDict(extra="forbid")

    pair_index: int = Field(ge=0)
    answer: Literal["preserves", "drops"]


class RefinementVerificationResponse(StructuredResponseModel):
    """Schema for the verification of one proposed revision."""

    model_config = ConfigDict(extra="forbid")
    direct_answer = True

    decisions: list[RefinementVerificationDecision]


class RelationCandidateDecision(StructuredResponseModel):
    """One closed relation label for one application-issued pair slot."""

    model_config = ConfigDict(extra="forbid")

    pair_index: int = Field(ge=0)
    label: Literal["none", "equivalent", "updates", "contradicts"]


class RelationCandidateResponse(StructuredResponseModel):
    """Exactly one decision for every candidate pair in the request."""
    operation_name: ClassVar[str] = "cross_document_relation"
    refusal_error_code: ClassVar[str] = "cross_document_relation_response_incomplete"

    model_config = ConfigDict(extra="forbid")
    direct_answer = True

    decisions: list[RelationCandidateDecision]


class RevisionAssessment(StructuredResponseModel):
    """Conditions for revising the incumbent with the current challenger."""

    same_knowledge_item: bool = Field(description=(
        "The challenger continues the same independently maintained fact, rule or decision "
        "about the same subject and concern. This is continuity through revision, not "
        "semantic equivalence: a compatible additional requirement can keep this identity."
    ))
    preserves_incumbent_truth: bool = Field(description=(
        "The challenger entails every assertion of the incumbent, including its population, "
        "time, modality and explicit sufficiency or exclusivity."
    ))
    challenger_is_complete_current_claim: bool = Field(description=(
        "The NEW challenger itself states the entire current proposition, including the "
        "preserved old requirement and added detail, without synthesizing missing text. "
        "Adding a requirement does not by itself make a current claim incomplete."
    ))


class ClaimRevisionDecision(StructuredResponseModel):
    """One fixed pair slot, including explicit unresolved and inapplicable results."""

    pair_index: int = Field(ge=0)
    status: Literal["resolved", "insufficient"]
    relation: SameUnitRelationAssessment | None = None
    revision_assessment: RevisionAssessment | None = None
    reason: str = Field(default="", max_length=1000)


class ClaimContradiction(StructuredResponseModel):
    """Applicable proof only for a contradictory pair."""

    same_subject_and_scope: bool
    incompatible_assertions: str = Field(min_length=1, max_length=1000)


class ClaimRevisionWireDecision(StructuredResponseModel):
    """An explicitly discovered relationship; omission is not UNRELATED."""

    existing_id: str = Field(pattern=r"^MEM-[0-9]{4}$")
    relation: Literal[
        "equivalent", "refines_challenger_to_candidate", "refines_candidate_to_challenger",
        "contradicts",
    ]
    reason: str = Field(default="", max_length=1000)
    contradiction: ClaimContradiction | None = Field(default=None, description=(
        "Provide a proof only for relation=contradicts. For equivalent and both refinement "
        "directions this field must be null; do not fill unrelated proof fields."))
    revision_assessment: RevisionAssessment | None = Field(default=None, description=(
        "Assess the NEW challenger replacing the OLD incumbent only for "
        "relation=refines_challenger_to_candidate. For equivalent, contradicts and "
        "refines_candidate_to_challenger this field must be null, even if its conditions "
        "could all be true. Field presence is not a request to fill it."))

    def row_error(self) -> str | None:
        """This relationship's meaning rule: only its relation carries its proof; None when it holds."""

        if self.relation == "contradicts":
            if (self.contradiction is None or not self.contradiction.same_subject_and_scope
                    or not self.contradiction.incompatible_assertions.strip()):
                return "CONTRADICTS requires overlapping scope and incompatible assertions"
        elif self.contradiction is not None:
            return "only CONTRADICTS may provide a contradiction proof"
        if self.revision_assessment is not None and self.relation != "refines_challenger_to_candidate":
            return "a revision proof applies only to challenger-to-candidate refinement"
        return None

    def decision(self) -> ClaimRevisionDecision:
        refinement = self.relation.startswith("refines_")
        return ClaimRevisionDecision(
            pair_index=0, status="resolved", reason=self.reason,
            revision_assessment=self.revision_assessment,
            relation=SameUnitRelationAssessment(
                classification="refines" if refinement else self.relation,
                direction=self.relation.removeprefix("refines_") if refinement else "symmetric",
                same_subject_and_scope=self.contradiction is not None,
                incompatible_assertions=self.contradiction.incompatible_assertions if self.contradiction else "",
                reason=self.reason,
            ),
        )


class ClaimCandidateResult(StructuredResponseModel):
    """Every requested candidate has one result, even when no edges were found."""

    candidate_id: str = Field(pattern=r"^NEW-[0-9]{4}$")
    relations: list[ClaimRevisionWireDecision]
    uncertain_existing_ids: list[Annotated[str, Field(pattern=r"^MEM-[0-9]{4}$")]]


class ClaimRevisionWireResponse(StructuredResponseModel):
    operation_name: ClassVar[str] = "claim_revision"
    refusal_error_code: ClassVar[str] = "claim_response_incomplete"
    results: list[ClaimCandidateResult]


class EntityBatchValidationDecision(StructuredResponseModel):
    """One semantic judgment for the mention it names."""

    model_config = ConfigDict(extra="forbid")

    mention: str
    matched_id: int | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = Field(default="", max_length=1000)


class EntityBatchValidationResponse(StructuredResponseModel):
    """One decision per mention in an entity ambiguity adjudication request."""

    model_config = ConfigDict(extra="forbid")
    direct_answer = True

    decisions: list[EntityBatchValidationDecision]


class RerankResponse(StructuredResponseModel):
    """Schema returned by memory reranking."""

    model_config = ConfigDict(extra="ignore")
    direct_answer = True

    ranking: list[int] = Field(default_factory=list)


class OfflineSemanticJudgeResponse(StructuredResponseModel):
    """One bounded, content-free decision for an offline semantic criterion."""

    model_config = ConfigDict(extra="forbid")
    direct_answer = True

    verdict: Literal[
        "criterion_satisfied",
        "criterion_not_satisfied",
        "insufficient_evidence",
    ]
    confidence: Literal["low", "medium", "high"]


class ExpectationJudgmentRow(StructuredResponseModel):
    """Whether one replayed case's output meets one expectation of its rubric."""

    model_config = ConfigDict(extra="forbid")
    expectation_id: str = Field(description="Copy one expectation ID unchanged.")
    item_ids: list[str] = Field(description=(
        "The IDs of the output items the expectation concerns; [] when no item bears on it."
    ))
    check: str = Field(description="One short sentence checking those items against the expectation.")
    verdict: Literal["met", "not_met", "unclear"] = Field(description=(
        "met when the output plainly meets the expectation, not_met when it plainly does not, "
        "unclear when the output alone cannot decide it."
    ))


class ExpectationJudgmentResponse(StructuredResponseModel):
    """The judge's closed choice on each expectation it was given, after a one-sentence written check."""

    model_config = ConfigDict(extra="forbid")
    direct_answer = True

    results: list[ExpectationJudgmentRow]


class SupportWitnessDelta(BaseModel):
    """Current refs this request read that support or oppose the claim."""

    model_config = ConfigDict(extra="forbid")
    support_witness_refs: list[str]
    opposing_witness_refs: list[str]


class SupportAssessmentWireRow(BaseModel):
    """One work's answer: its status and the fields that status uses, every other field null.

    The row is one flat object, so every provider decodes the same shape. Which
    fields a status carries is this row's meaning rule, which the Support decoder
    checks: a row that breaks it is rejected and re-asked alone.
    """

    STATUS_FIELDS: ClassVar[dict[str, tuple[str, ...]]] = {
        "continue": ("witness_delta",),
        "supported": ("primary_ref", "required_refs", "evidence_displays"),
        "unsupported": (),
    }

    model_config = ConfigDict(extra="forbid")
    work_id: str
    status: Literal["continue", "supported", "unsupported"]
    witness_delta: SupportWitnessDelta | None = Field(default=None, description=(
        "continue: the current refs of this request that support or oppose the claim. Null otherwise."
    ))
    primary_ref: str | None = Field(default=None, description="supported: the Primary ref. Null otherwise.")
    required_refs: list[str] | None = Field(default=None, description=(
        "supported: the Required refs, possibly none. Null otherwise."
    ))
    evidence_displays: list[EvidenceDisplay] | None = Field(default=None, description=(
        "supported: one display for each selected ref. Null otherwise."
    ))

    def row_error(self) -> str | None:
        """This row's meaning rule: its status carries exactly the fields it uses; None when it holds."""

        used = self.STATUS_FIELDS[self.status]
        for field in ("witness_delta", "primary_ref", "required_refs", "evidence_displays"):
            if (getattr(self, field) is None) == (field in used):
                return f"a {self.status} row {'needs' if field in used else 'leaves null'} {field}"
        if self.status == "supported":
            try:
                validate_evidence_displays(self.primary_ref, self.required_refs, self.evidence_displays)
            except ValueError as error:
                return str(error)
        return None


class SupportAssessmentWireResponse(BaseModel):
    operation_name: ClassVar[str] = "support_assessment"
    refusal_error_code: ClassVar[str] = "support_response_incomplete"
    results: list[SupportAssessmentWireRow]


class ChangeImpactWireResult(BaseModel):
    """Whether one revision's changes can affect one fixed claim, without generated prose."""

    model_config = ConfigDict(extra="forbid")
    work_id: str
    impact: Literal["affected", "unaffected"]


class ChangeImpactWireResponse(BaseModel):
    operation_name: ClassVar[str] = "change_impact"
    refusal_error_code: ClassVar[str] = "change_impact_response_incomplete"
    direct_answer: ClassVar[bool] = True

    results: list[ChangeImpactWireResult]


class MemoryStructuredClient(LiteLlmStructuredClient):
    """The core structured client with the Memory module's calls."""

    async def evaluate_revision_work(self, prompt, *, response_format, model=None, images=()):
        return await self.answer_schema(
            prompt, response_format=response_format, model=model, images=images)

    async def assess_claim_revisions(
        self, prompt: str, *, model: str | None = None, images: StructuredImageInputs = (),
    ) -> ClaimRevisionWireResponse:
        return await self.answer_schema(
            prompt, response_format=ClaimRevisionWireResponse, model=model, images=images,
        )

    async def extract_projection_fragment_memories(
        self,
        prompt: str,
        *,
        model: str | None = None,
        images: StructuredImageInputs = (),
    ) -> ProjectionFragmentMemoryExtractionResponse:
        return await self.answer_schema(
            prompt, response_format=ProjectionFragmentMemoryExtractionResponse,
            model=model,
            images=images,
        )

    async def admit_candidates(
        self, prompt: str, *, model: str | None = None,
        images: StructuredImageInputs = (),
    ) -> CandidateAdmissionResponse:
        return await self.answer_schema(
            prompt, response_format=CandidateAdmissionResponse, model=model, images=images,
        )

    async def verify_refinements(
        self, prompt: str, *, model: str | None = None,
    ) -> RefinementVerificationResponse:
        return await self.answer_schema(
            prompt, response_format=RefinementVerificationResponse, model=model)

    async def classify_same_unit_pairs(
        self,
        prompt: str,
        *,
        model: str | None = None,
    ) -> SameUnitPairResponse:
        return await self.answer_schema(
            prompt, response_format=SameUnitPairResponse,
            model=model,
        )

    async def classify_relation_candidates(
        self, prompt: str, *, model: str | None = None,
    ) -> RelationCandidateResponse:
        return await self.answer_schema(
            prompt, response_format=RelationCandidateResponse, model=model,
        )

    async def validate_entity_batch(
        self,
        prompt: str,
        *,
        model: str | None = None,
    ) -> EntityBatchValidationResponse:
        return await self.answer_schema(
            prompt, response_format=EntityBatchValidationResponse,
            model=model,
        )

    async def rerank_memories(
        self,
        prompt: str,
        *,
        model: str | None = None,
    ) -> RerankResponse:
        return await self.answer_schema(
            prompt, response_format=RerankResponse,
            model=model,
        )

    async def judge_offline_semantics(
        self,
        prompt: str,
        *,
        model: str | None = None,
    ) -> OfflineSemanticJudgeResponse:
        return await self.answer_schema(
            prompt, response_format=OfflineSemanticJudgeResponse,
            model=model,
        )

    async def judge_offline_expectations(
        self,
        prompt: str,
        *,
        model: str | None = None,
    ) -> ExpectationJudgmentResponse:
        return await self.answer_schema(
            prompt, response_format=ExpectationJudgmentResponse,
            model=model,
        )
