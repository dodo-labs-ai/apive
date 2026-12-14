"""Provider-owned native compilation through the actual projection/reading seam."""
import hashlib
import json
import pytest
from apive.source_structure.evidence_fragments import build_revision_fragment_index
from apive.pipeline.source_projection_adapters import project_source_item
from apive.source_structure.revision_reading import build_revision_reading_index
from apive.source_adapters.confluence_storage import parse_storage
from tests.source_adapters.test_source_projection_adapters import (
    _inputs,
    _item,
)
def projection(storage, prior=None, normalized="INTENTIONALLY WRONG NORMALIZATION"):
    item = _item(item_id="confluence-123", title="Rules", extra={"page_id": "123"})
    raw, body = _inputs(item, storage.encode(), markdown=normalized)
    return project_source_item(
        source_id="src", source_type="confluence", run_id="r2" if prior else "r1",
        item=item, raw=raw, normalized=body,
        prior_unit_revision=prior.source_unit_revisions[0] if prior else None,
        prior_observation_revisions={r.observation_id: r for r in prior.observation_revisions} if prior else None,
    )




def test_storage_is_stored_as_canonical_markdown_of_the_fetched_body():
    native = '<h2>Eligibility</h2><p>Only after cutoff &amp; approval.</p>'
    projected = projection(native)
    revision = projected.observation_revisions[0]
    record = json.loads(revision.content)
    assert record["body"] == "## Eligibility\n\nOnly after cutoff & approval."
    assert record["representation"] == "confluence-page:2"
    index = build_revision_fragment_index(revision)
    assert not index.errors
    assert [f.presentation_text for f in index.fragments] == ["## Eligibility", "Only after cutoff & approval.", "Rules"]
    assert all("WRONG NORMALIZATION" not in f.presentation_text for f in index.fragments)
    for fragment in index.fragments:
        anchor = fragment.anchor
        assert hashlib.sha256(revision.content[anchor.range_start:anchor.range_end].encode()).hexdigest() == fragment.raw_content_sha256


def test_each_table_row_is_a_fragment_read_under_the_header_and_its_lead_in():
    revision = projection(
        "<p>Component owners:</p><table><tbody><tr><th>Component</th><th>Owner</th></tr>"
        "<tr><td>Payslip</td><td>Ann</td></tr><tr><td>Posting</td><td>Bo</td></tr></tbody></table>"
    ).observation_revisions[0]
    fragments = build_revision_fragment_index(revision).fragments
    body = [fragment for fragment in fragments if fragment.reading.field == "/body"]
    lead_in, header, payslip, posting = body

    assert [(fragment.fragment_type, fragment.presentation_text) for fragment in body] == [
        ("canonical-markdown-paragraph", "Component owners:"),
        ("canonical-markdown-table-header", "| Component | Owner |\n| --- | --- |"),
        ("canonical-markdown-table-row", "| Payslip | Ann |"),
        ("canonical-markdown-table-row", "| Posting | Bo |"),
    ]
    reading = build_revision_reading_index(revision, fragments)
    assert reading.lists == ()
    expanded = reading.expand((posting,))
    assert set(expanded.fragments) >= {lead_in, header, posting} and payslip not in expanded.fragments
    assert expanded.authority_anchors == (posting.anchor,)


def test_native_code_cdata_is_literal_while_formatted_children_are_decoded():
    parsed = parse_storage('<p><code><strong>A7</strong> &amp; B</code></p><ac:structured-macro ac:name="code"><ac:parameter ac:name="language">xml</ac:parameter><ac:plain-text-body><![CDATA[<rule>&amp;</rule>]]></ac:plain-text-body></ac:structured-macro>')
    assert parsed.fragments[0].presentation == "A7 & B"
    assert "<rule>&amp;</rule>" in parsed.fragments[1].presentation




@pytest.mark.parametrize("native", [
    '<p>unclosed',
    '<p><em>crossed</p></em>',
    '<p>&undefined;</p>',
    '<p a="1" a="2">Twice</p>',
    '<ac:structured-macro ac:name="code"><ac:plain-text-body><![CDATA[cut off</ac:plain-text-body></ac:structured-macro>',
])
def test_storage_that_is_not_well_formed_still_projects_every_word(native):
    revision = projection('<p>Safe rule.</p>' + native).observation_revisions[0]
    body = json.loads(revision.content)["body"]
    assert body.startswith("Safe rule.")
    assert all(word in body for word in ("unclosed", "crossed", "undefined", "Twice", "cut off") if word in native)
    assert not build_revision_fragment_index(revision).errors


@pytest.mark.parametrize("macro, expected", [
    ('<ac:structured-macro ac:name="children"/>', "[Macro children]"),
    ('<ac:structured-macro ac:name="diagram" ac:macro-id="m"><ac:parameter ac:name="diagramName">Payment flow</ac:parameter>'
     '<ac:parameter ac:name="revision">7</ac:parameter><ac:parameter ac:name="">default</ac:parameter>'
     '<ac:parameter ac:name="empty"></ac:parameter></ac:structured-macro>',
     "[Macro diagram: diagramName=Payment flow; revision=7; default]"),
    ('<ac:structured-macro ac:name="tree"><ac:parameter ac:name="root"><ac:link><ri:page ri:content-title="Home"/></ac:link>'
     '</ac:parameter></ac:structured-macro>', "[Macro tree: root=[page: content-title=Home]]"),
    ('<ac:structured-macro ac:name="status"><ac:parameter ac:name="title">Pass</ac:parameter>'
     '<ac:parameter ac:name="subtle">true</ac:parameter></ac:structured-macro>', "[Macro status: title=Pass; subtle=true]"),
    ('<ac:structured-macro ac:name="status"><ac:parameter ac:name="title">Pass</ac:parameter>'
     '<ac:parameter ac:name="title">Fail</ac:parameter></ac:structured-macro>', "[Macro status: title=Pass; title=Fail]"),
    ('<ac:structured-macro ac:name="jira"><ac:parameter ac:name="jqlQuery">project = PAY</ac:parameter></ac:structured-macro>',
     "[Macro jira: jqlQuery=project = PAY]"),
])
def test_macro_outside_a_declared_rule_states_its_own_envelope_and_nothing_else(macro, expected):
    parsed = parse_storage('<p>Safe rule.</p>' + macro)
    assert [fragment.presentation for fragment in parsed.fragments] == ["Safe rule.", expected]
    changed = parse_storage('<p>Safe rule.</p>' + macro.replace('ac:name="', 'ac:name="x', 1))
    assert changed.fragments[1].content_value != parsed.fragments[1].content_value


def test_undeclared_plain_text_macro_body_is_literal():
    parsed = parse_storage('<ac:structured-macro ac:name="uml"><ac:parameter ac:name="format">svg</ac:parameter>'
                           '<ac:plain-text-body><![CDATA[A -> B : <pay>\n  note right]]></ac:plain-text-body></ac:structured-macro>')
    assert [fragment.presentation for fragment in parsed.fragments] == ["Macro uml\nformat: svg\nA -> B : <pay>\n  note right\n"]


def test_inline_only_container_body_stays_one_selection():
    parsed = parse_storage('<ac:structured-macro ac:name="tooltip"><ac:parameter ac:name="tip">Net of tax</ac:parameter>'
                           '<ac:rich-text-body>Gross <strong>pay</strong></ac:rich-text-body></ac:structured-macro>')
    assert [fragment.presentation for fragment in parsed.fragments] == ["Macro tooltip\ntip: Net of tax\nGross pay"]


def test_editor_instructions_and_opaque_identities_are_not_page_content():
    parsed = parse_storage(
        '<p><ac:placeholder>Type the decision here</ac:placeholder></p>'
        '<p>Decided: <ac:placeholder ac:type="mention">@owner</ac:placeholder>ship it '
        '<ac:emoticon ac:name="tick" ac:emoji-shortname=":check_mark:" ac:emoji-id="atlassian-check_mark"/></p>'
        '<ac:task-list><ac:task><ac:task-id>4</ac:task-id><ac:task-uuid>0e1f</ac:task-uuid>'
        '<ac:task-status>incomplete</ac:task-status><ac:task-body>Approve rollout.</ac:task-body></ac:task></ac:task-list>')
    assert [fragment.presentation for fragment in parsed.fragments] == [
        "Decided: ship it [Emoticon: tick]", "Task (incomplete): Approve rollout."]
    renamed = parse_storage('<p>Decided: ship it <ac:emoticon ac:name="tick" ac:emoji-id="other"/></p>')
    assert renamed.fragments[0].content_value != parsed.fragments[0].content_value


def test_elements_and_placements_outside_the_documented_grammar_keep_their_text():
    parsed = parse_storage(
        '<ac:layout><ac:layout-section ac:type="four_equal"><ac:layout-cell>Loose &amp; unwrapped<p>Wrapped.</p></ac:layout-cell>'
        '</ac:layout-section></ac:layout><small>Fine print.</small>'
        '<ul><li>First</li><ul><li>Nested directly</li></ul><li>Second</li></ul>')
    assert [(fragment.kind, fragment.presentation) for fragment in parsed.fragments] == [
        ("text", "Loose & unwrapped"), ("p", "Wrapped."), ("small", "Fine print."),
        ("ul", "- First\n  - Nested directly\n- Second"),
    ]
    source = '<ac:layout><ac:layout-section ac:type="four_equal"><ac:layout-cell>Loose &amp; unwrapped'
    assert source[parsed.fragments[0].start:parsed.fragments[0].end] == "Loose &amp; unwrapped"


def test_table_inside_a_cell_is_that_cells_content():
    parsed = parse_storage('<table><tr><th>Case</th><th>Detail</th></tr><tr><td>14</td><td>'
                           '<table><tr><th>Period</th><th>Allowed</th></tr><tr><td>Current</td><td>No</td></tr></table>'
                           '</td></tr></table>')
    assert [fragment.kind for fragment in parsed.fragments] == ["table-header", "table-row"]
    assert parsed.fragments[1].presentation == "Case: 14\nDetail: Row 1:\nPeriod: Period\nAllowed: Allowed\nRow 2:\nPeriod: Current\nAllowed: No"


def test_table_without_a_rectangular_grid_is_one_whole_selection():
    parsed = parse_storage('<p>Rule.</p><table><tr><th>Case</th><th>Period</th></tr><tr><td>14</td></tr>'
                           '<tr><td rowspan="9">15</td><td>Next</td></tr></table>')
    assert [(fragment.kind, fragment.presentation) for fragment in parsed.fragments] == [
        ("p", "Rule."), ("table", "Case | Period\n14\n15 | Next")]


def test_row_and_column_spans_preserve_stored_values_in_readable_rows():
    parsed = parse_storage('<table><tr><th>Case</th><th>Period</th><th>Result</th></tr><tr><td rowspan="2">14</td><td>Current</td><td>No</td></tr><tr><td colspan="2">Next period</td></tr></table>')
    assert parsed.fragments[-1].presentation == "Case: 14 [cell from row 2]\nPeriod / Result (columns 2–3): Next period"


def test_deleted_text_and_ordered_nested_lists_keep_authored_meaning():
    parsed = parse_storage('<p><del>Use A.</del> Use B.</p><ol start="3"><li>First<ul><li>Nested</li></ul></li><li value="7">Second</li></ol>')
    assert parsed.fragments[0].presentation == "[Deleted text: Use A.] Use B."
    assert parsed.fragments[1].presentation == "3. First\n  - Nested\n7. Second"


def test_table_content_outside_cells_stays_in_one_whole_table_selection():
    parsed = parse_storage('<table><tbody><p>Only for emergencies.</p><tr><td>Allowed</td></tr></tbody></table>')
    assert [(fragment.kind, fragment.presentation) for fragment in parsed.fragments] == [
        ("table", "Only for emergencies.\nAllowed")]


def test_preformatted_whitespace_is_preserved():
    source = '<pre>    if x:\n        y()\n</pre>'
    parsed = parse_storage(source)
    assert parsed.fragments[0].presentation == "Preformatted text:\n    if x:\n        y()\n"


def test_container_macros_keep_table_structure_and_image_labels():
    parsed = parse_storage('<ac:structured-macro ac:name="info"><ac:rich-text-body><table><tr><th>Period</th><th>Allowed</th></tr><tr><td>Current</td><td>No</td></tr></table><ac:image ac:alt="Target design" ac:title="Proposed"><ri:attachment ri:filename="design.png"/></ac:image></ac:rich-text-body></ac:structured-macro>')
    text = parsed.fragments[0].presentation
    assert "Period: Current\nAllowed: No" in text
    assert "alt: Target design" in text and "title: Proposed" in text


def test_styled_wrapper_is_retained_in_its_complete_selection():
    parsed = parse_storage('<div style="color:red"><p>Use B.</p></div>')
    assert len(parsed.fragments) == 1
    assert "Use B." in parsed.fragments[0].presentation
    assert "style: color:red" in parsed.fragments[0].presentation


def test_native_directory_macro_omits_navigation_without_erasing_authored_siblings():
    native = ('<p>Generated by the deployment process.'
              '<ac:structured-macro ac:name="toc" ac:macro-id="directory">'
              '<ac:parameter ac:name="minLevel">2</ac:parameter>'
              '<ac:parameter ac:name="include">Eligibility.*</ac:parameter>'
              '</ac:structured-macro>Only for approved runs.</p>'
              '<h2>Page Properties</h2><p>Approval remains required.</p>')
    projected = projection(native)
    revision = projected.observation_revisions[0]
    index = build_revision_fragment_index(revision)
    assert not index.errors
    assert json.loads(revision.content)["body"] == (
        "Generated by the deployment process. *[toc: minLevel=2, include=Eligibility.\\*]* Only for approved runs."
        "\n\n## Page Properties\n\nApproval remains required."
    )
    assert [f.presentation_text for f in index.fragments[1:-1]] == ["## Page Properties", "Approval remains required."]
    assert index.fragments[0].anchor.range_start is not None
    assert index.fragments[0].raw_content_sha256 == hashlib.sha256(
        revision.content[index.fragments[0].anchor.range_start:index.fragments[0].anchor.range_end].encode()
    ).hexdigest()


def test_native_directory_only_container_is_not_authored_evidence():
    parsed = parse_storage('<p><ac:structured-macro ac:name="toc"/></p><h1>Scope</h1><p>Only after approval.</p>')
    assert [f.presentation for f in parsed.fragments] == ["Scope", "Only after approval."]


@pytest.mark.parametrize("body, expected", [
    ('<ac:rich-text-body><p>Hidden rule.</p></ac:rich-text-body>', "Hidden rule."),
    ('<ac:parameter ac:name="unsupported">Only after approval.</ac:parameter>', "unsupported=Only after approval."),
])
def test_undeclared_directory_content_does_not_silently_disappear(body, expected):
    index = build_revision_fragment_index(projection(
        '<p>Safe rule.</p><ac:structured-macro ac:name="toc">' + body + '</ac:structured-macro>'
    ).observation_revisions[0])
    assert not index.errors
    assert any(expected in fragment.presentation_text for fragment in index.fragments)


