"""Public binding/selection seams for source-bound readable interpretation."""
import hashlib
from dataclasses import replace
import pytest
from apive.source_structure.text_view import TextEvidenceView
from apive.source_structure.evidence_fragments import build_revision_fragment_index, verify_text_evidence_view
from tests.source_adapters.test_confluence_native_evidence import (
    projection,
)
def test_header_and_inherited_cell_have_exact_origins_and_cannot_be_fabricated():
    native = '<table><tr><th>Region</th><th>Rule</th></tr><tr><td rowspan="2">US</td><td>Require approval.</td></tr><tr><td>Require two reviewers.</td></tr></table>'
    revision = projection(native).observation_revisions[0]
    index = build_revision_fragment_index(revision)
    row = next(f for f in index.fragments if 'Require two reviewers.' in f.presentation_text)
    view = row.text_view
    assert view is not None and len(view.origins) == 2
    assert TextEvidenceView.from_payload(view.payload()) == view
    for origin in view.origins:
        assert hashlib.sha256(revision.content[origin.anchor.range_start:origin.anchor.range_end].encode()).hexdigest() == origin.raw_content_sha256
    kwargs = dict(anchor=row.anchor, raw_content_sha256=row.raw_content_sha256,
                  presentation_sha256=row.presentation_sha256, excerpt=row.presentation_text, index=index)
    verify_text_evidence_view(revision, text_view=view, **kwargs)
    for bad in (replace(view, origins=()), replace(view, version=99),
                replace(view, origins=(replace(view.origins[0], raw_content_sha256='0' * 64), *view.origins[1:]))):
        with pytest.raises(ValueError):
            verify_text_evidence_view(revision, text_view=bad, **kwargs)










