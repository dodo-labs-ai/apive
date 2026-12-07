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


def stored_view_row(fragment, revision):
    import json
    profile = revision.evidence_profile
    return dict(id='ref', role='primary', part_kind='text', observation_id=revision.observation_id,
        observation_revision_id=revision.id, anchor_kind=fragment.anchor.kind.value,
        range_start=fragment.anchor.range_start, range_end=fragment.anchor.range_end, fragment_id=None,
        current_revision_id=revision.id, content=revision.content, metadata_json='{}', observation_type='page_body',
        profile_name=profile.name, profile_version=profile.version, coordinate_space=profile.coordinate_space.value,
        representation_schema_name=profile.schema_name, representation_schema_version=profile.schema_version,
        excerpt=fragment.presentation_text, unit_excerpt=fragment.presentation_text, display_text=None,
        raw_content_sha256=fragment.raw_content_sha256, presentation_sha256=fragment.presentation_sha256,
        text_view_json=json.dumps(fragment.text_view.payload()))


def test_sqlite_delivery_preserves_view_and_history_but_rejects_corrupt_origins():
    import json
    from apive.storage.database import Database
    revision = projection('<table><tr><th>Rule</th></tr><tr><td>Require approval.</td></tr></table>').observation_revisions[0]
    fragment = next(f for f in build_revision_fragment_index(revision).fragments if f.fragment_type.endswith('table-row'))
    row = stored_view_row(fragment, revision)
    delivered = Database._project_memory_evidence_item(row)
    assert delivered.text_view == fragment.text_view and delivered.interpretation_available
    descriptor = json.loads(row['text_view_json'])
    descriptor['version'] = 99
    historical = Database._project_memory_evidence_item({**row, 'text_view_json': json.dumps(descriptor)})
    assert historical.reference_id == delivered.reference_id and historical.excerpt == delivered.excerpt
    assert not historical.interpretation_available
    descriptor['origins'][0]['raw_content_sha256'] = '0' * 64
    with pytest.raises(ValueError, match='origin integrity'):
        Database._project_memory_evidence_item({**row, 'text_view_json': json.dumps(descriptor)})


README_BADGES = '<p>\n  <a href="ci.yml"><img alt="CI" src="badge.svg"></a>\n  <img alt="License" src="license.svg">\n</p>'
def markdown_projection(body, prior=None):
    from apive.sources.representation import MARKDOWN_STRUCTURAL_PROFILE
    value = projection(f'<p>{hashlib.sha256(body.encode()).hexdigest()}</p>', prior)
    revision = value.observation_revisions[0]
    return replace(value, observation_revisions=(replace(revision, content=body,
        semantic_hash=hashlib.sha256(body.encode()).hexdigest(), evidence_profile=MARKDOWN_STRUCTURAL_PROFILE),))


def test_sqlite_delivery_verifies_markdown_evidence_beside_an_image_only_html_block():
    from apive.storage.database import Database
    body = 'Agents cite the source text they rest on.'
    revision = markdown_projection(f'# Project\n\n{README_BADGES}\n\n{body}\n').observation_revisions[0]
    fragment = next(f for f in build_revision_fragment_index(revision).fragments if f.presentation_text == body)
    delivered = Database._project_memory_evidence_item(stored_view_row(fragment, revision))
    assert delivered.text_view == fragment.text_view and delivered.excerpt == body


