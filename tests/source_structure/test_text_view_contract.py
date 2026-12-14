"""Public binding/selection seams for source-bound readable interpretation."""
import hashlib
from dataclasses import replace
import pytest
from apive.source_structure.text_view import TextEvidenceView
from apive.source_structure.evidence_fragments import build_revision_fragment_index, verify_text_evidence_view
import json
from apive.source_adapters.contracts import canonical_record_profile
from tests.source_structure.test_evidence_fragments import _revision


def _pinned_storage_revision(native):
    """A page stored before canonical Markdown, read under its pinned storage schema."""
    record = {"title": "Rules", "body": native, "representation": "confluence-page-storage:1"}
    return _revision(json.dumps(record), canonical_record_profile("confluence-page-storage", 1))
def test_header_and_inherited_cell_have_exact_origins_and_cannot_be_fabricated():
    native = '<table><tr><th>Region</th><th>Rule</th></tr><tr><td rowspan="2">US</td><td>Require approval.</td></tr><tr><td>Require two reviewers.</td></tr></table>'
    revision = _pinned_storage_revision(native)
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










