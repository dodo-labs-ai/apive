"""One reading relation decides Primary authority, the Support delta and exact correspondence."""
from __future__ import annotations
from dataclasses import replace
import pytest
from apive.source_adapters.contracts import (
    CanonicalRecordField,
    CanonicalRecordSchema,
    RecordSection,
)
def _spanning(rows: int) -> str:
    return (
        '<table><tr><th>Group</th><th>Rule</th></tr>'
        f'<tr><td rowspan="{rows}">Payroll</td><td>Rule A</td></tr>'
        + "".join(f"<tr><td>Rule {chr(66 + index)}</td></tr>" for index in range(rows - 1))
        + "</table>"
    )


def _drawio(parameters: str) -> str:
    return (
        '<ac:structured-macro ac:name="drawio"><ac:parameter ac:name="diagramName">flow</ac:parameter>'
        f"{parameters}</ac:structured-macro><p>Approval required.</p>"
    )


_RECORD = {"body": "Approval is required.\n\nAudit every run.", "owner": "team_alpha", "note": "draft"}
def _schema(version: int, **changes) -> CanonicalRecordSchema:
    return replace(CanonicalRecordSchema(
        name="test-record", version=version,
        fields=(CanonicalRecordField("/body", nested_profile="plain-text"),
                CanonicalRecordField("/owner", contextual=True)),
        sections=(RecordSection(("/body",)),),
        model_interpretation="The owner decides the rule.",
    ), **changes)


def test_only_a_contextual_field_can_be_shown_without_governing_interpretation() -> None:
    with pytest.raises(ValueError, match="contextual"):
        CanonicalRecordField("/body", governs_interpretation=False)


