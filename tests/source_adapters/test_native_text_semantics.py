"""Native format contracts through parsing, projection and revision planning."""
import json
from dataclasses import asdict
from pathlib import Path
import pytest
from apive.source_structure.evidence_fragments import build_revision_fragment_index
from apive.source_adapters.confluence_storage import parse_storage
from apive.source_adapters.jira_html import LEGACY_RENDERED_HTML_FORMAT, parse_rendered_html
from tests.source_adapters.test_jira_native_evidence import (
    projection as jira_projection,
)
FROZEN = json.loads((Path(__file__).parents[1] / "fixtures/native_text_v1_contract.json").read_text())["cases"]
FROZEN_EVIDENCE = json.loads((Path(__file__).parents[1] / "fixtures/native_text_v1_evidence_rows.json").read_text())["cases"]
@pytest.mark.parametrize("case", FROZEN, ids=lambda case: case["source"])
def test_registered_v1_native_contract_preserves_frozen_outputs(case):
    parser = parse_storage if case["source"] == "confluence" else LEGACY_RENDERED_HTML_FORMAT.parse
    assert json.loads(json.dumps(asdict(parser(case["input"])))) == case["parsed"]


@pytest.mark.parametrize("case", FROZEN_EVIDENCE, ids=lambda case: case["source"])
def test_persisted_v1_evidence_is_readable_under_compatible_extension(case):
    from apive.storage.database import Database
    row = case['row']
    result = Database._project_memory_evidence_item(row)
    assert result.interpretation_available
    assert result.excerpt == row['excerpt']
    assert result.anchor.range_start == row['range_start']
    assert result.raw_content_sha256 == row['raw_content_sha256']


@pytest.mark.parametrize('profile', ['markdown', 'plain'])
def test_standard_text_duplicate_growth_authorizes_only_unique_material(profile):
    from tests.source_structure.test_evidence_fragments import _revision, MARKDOWN_PROFILE, PLAIN_PROFILE
    from apive.source_structure.evidence_fragments import revision_changed_structural_ranges
    fmt = MARKDOWN_PROFILE if profile == 'markdown' else PLAIN_PROFILE
    base = _revision('TBD\n\nRule A.\n', fmt)
    target = _revision('TBD\n\nRule A.\n\nTBD\n\nRule B.\n', fmt)
    changed = revision_changed_structural_ranges(base, target)
    assert [target.content[start:end].strip() for start, end in changed] == ['Rule B.']
    current = revision_changed_structural_ranges(base, target, purpose='current')
    assert [target.content[start:end].strip() for start, end in current].count('TBD') == 2


def test_layout_cell_heading_does_not_govern_another_column():
    body = '<ac:layout><ac:layout-section ac:type="two_equal"><ac:layout-cell><h2>US only</h2><p>Rule A.</p></ac:layout-cell><ac:layout-cell><p>Rule B.</p></ac:layout-cell></ac:layout-section></ac:layout>'
    parsed = parse_storage(body)
    rule_b = next(f for f in parsed.fragments if f.presentation == 'Rule B.')
    heading = next(f for f in parsed.fragments if f.presentation == 'US only')
    scoped = next(g for g in parsed.groups if g.start == heading.start)
    assert scoped.end <= rule_b.start


@pytest.mark.parametrize("wrapper", [
    '<div class="table-wrap">{body}</div>',
    '<div class="panel" style="border-width: 2px;"><div class="panelContent">{body}</div></div>',
])
def test_jira_layout_keeps_row_granularity_and_interpretation(wrapper):
    table = '<table class="confluenceTable"><tbody><tr><th class="confluenceTh">Rule</th></tr><tr><td class="confluenceTd">Approval required.</td></tr></tbody></table>'
    target = jira_projection('Approval required.', wrapper.format(body=table))
    index = build_revision_fragment_index(target.observation_revisions[0])
    assert not index.errors
    row = next(f for f in index.fragments if f.fragment_type.endswith('table-row'))
    assert row.presentation_text.endswith('Rule: Approval required.')
    assert row.text_view.origins
    assert '<table' not in row.presentation_text


@pytest.mark.parametrize("html,expected", [
    ('<p><a class="user-hover" href="/secure/ViewProfile.jspa?name=alex">Alex</a> approves.</p>', 'Alex (/secure/ViewProfile.jspa?name=alex)'),
    ('<p><a class="user-hover" rel="alex" href="/secure/ViewProfile.jspa?name=alex">Alex</a> approves.</p>', 'user: alex'),
    ('<p><font color="#ff0000">Approval required.</font></p>', '#ff0000'),
    ('<p>Ready <img class="emoticon" src="/images/icons/emoticons/smile.png" alt=":)" /></p>', ':)'),
    ('<div class="preformatted panel" style="border-width: 1px;"><div class="preformattedContent panelContent"><pre>a\n  b</pre></div></div>', 'a\n  b'),
])
def test_jira_semantic_controls_are_readable(html, expected):
    parsed = parse_rendered_html(html)
    assert expected in '\n'.join(f.presentation for f in parsed.fragments)


def test_jira_comment_rendering_preserves_valid_issue_projection():
    target = jira_projection('Core rule.', '<p>Core rule.</p>', comments=[{
        'id': '501', 'body': 'Alex approves.',
        'renderedBody': '<p><a class="user-hover" href="/secure/ViewProfile.jspa?name=alex">Alex</a> approves.</p>',
    }])
    assert len(target.observation_revisions) == 2


def test_confluence_task_status_is_meaning_not_layout():
    body = '<ac:task-list><ac:task><ac:task-id>1</ac:task-id><ac:task-status>incomplete</ac:task-status><ac:task-body>Approve rollout.</ac:task-body></ac:task></ac:task-list>'
    before = parse_storage(body).fragments[0]
    after = parse_storage(body.replace('incomplete', 'complete')).fragments[0]
    assert 'incomplete' in before.presentation
    assert 'Approve rollout.' in before.presentation
    assert before.content_value != after.content_value


@pytest.mark.parametrize('name', ['include', 'children', 'excerpt-include', 'unknown-query'])
def test_external_or_unknown_confluence_macro_cannot_fake_complete_evidence(name):
    parsed = parse_storage(f'<p>Authored rule.</p><ac:structured-macro ac:name="{name}" />')
    assert [fragment.presentation for fragment in parsed.fragments] == ['Authored rule.', f'[Macro {name}]']


