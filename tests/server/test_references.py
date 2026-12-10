"""References name what they open, whatever characters its ids hold."""

from __future__ import annotations

import pytest

from apive.server.references import (
    Reference,
    artifact_reference,
    document_reference,
    parse_reference,
    passage_reference,
    source_artifact_reference,
)


@pytest.mark.parametrize("identifier", ["unit-1", "unit:a/b_c d", "单元%3A"])
def test_a_reference_parses_back_to_its_ids(identifier) -> None:
    assert parse_reference(passage_reference(identifier)) == Reference("psg", (identifier,))
    assert parse_reference(document_reference(identifier)) == Reference("doc", (identifier,))
    assert parse_reference(artifact_reference(identifier, "pdf")) == Reference("art", ("pdf", identifier))
    assert parse_reference(source_artifact_reference(identifier)) == Reference("rev", (identifier,))


@pytest.mark.parametrize("text", ["", "doc", "doc_", "_x", "art_pdf:", "/api/v1/documents/d/content"])
def test_other_text_is_no_reference(text) -> None:
    assert parse_reference(text) is None
