"""Every registered source type stores its body text as canonical Markdown.

Each type has a sample here: a provider body carrying the markup that used to
reach readers (styled spans, retained HTML lists and tables, padded tables,
field objects). The sample goes through the type's own Gene normalization and
projection, and every text the stored Observations hold is checked: no tag,
no attribute, no JSON object where a value belongs, and no padded table. A
registered type without a sample fails, so a new type cannot skip the rule.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import datetime, timezone

import pytest
from markdown_it import MarkdownIt

from apive.genes import GENE_REGISTRY
from apive.models import ContentItem, NormalizedContent, RawContent
from apive.pipeline.source_projection_adapters import project_source_item
from apive.source_types import registered_source_types
from tests.source_types.test_evidence_catalog_source_matrix import _projection_inputs
from tests.support.conversation_fixture import teams_unit_payload

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)
NOISY_HTML = (
    '<h2>Approval</h2><p><span style="color: var(--ds-text-danger)">Payroll runs need two approvers.</span></p>'
    '<ol start="3"><li><span style="font-size:14px">Stop the run</span></li><li>Notify <b>finance</b></li></ol>'
    '<table><tr><th>Code</th><th>Rule</th></tr><tr><td><p>A7</p></td><td><ul><li>Two</li></ul></td></tr></table>'
    '<pre class="language-python">submit()</pre>'
    '<p>See <a href="https://example.test/guide" title="https://example.test/guide">https://example.test/guide</a>.</p>'
)
NOISY_MARKDOWN = (
    "# Approval\n\nPayroll runs need <b>two</b> approvers.\n\n"
    "| Code      | Rule          |\n|-----------|---------------|\n| A7        | Two           |\n\n"
    "<details><summary>Exceptions</summary>\n\nNone.\n\n</details>\n"
)
AUTHORED = ("Payroll runs need", "approvers", "A7", "Two")
_md = MarkdownIt("commonmark", {"html": True}).enable("table")


def _item(item_id: str, **extra: object) -> ContentItem:
    return ContentItem(
        item_id=item_id, title="Payroll guide", source_url=f"https://example.test/{item_id}",
        last_modified=NOW, version="2", extra=dict(extra),
    )


async def _document(source_type: str, config: dict, item: ContentItem, body: bytes, content_type: str):
    raw = RawContent(item=item, body=body, content_type=content_type)
    normalized = await GENE_REGISTRY[source_type](config, "src").normalize(raw)
    return project_source_item(
        source_id="src", source_type=source_type, run_id="r1", item=item, raw=raw, normalized=normalized,
    )


async def _confluence():
    return await _document(
        "confluence", {"base_url": "https://confluence.example.test", "token": "x"},
        _item("confluence-42", page_id="42", space_key="ENG"),
        NOISY_HTML.encode(), "text/html",
    )


async def _feishu():
    item, raw, _, _ = _projection_inputs("feishu", "Payroll runs need <b>two</b> approvers.", version="1")
    payload = json.loads(raw.body)
    run = payload["blocks"][1]["text"]["elements"][0]["text_run"]
    run["text_element_style"] = {"bold": True, "text_color": 3}
    return await _document(
        "feishu", {"app_id": "cli_example", "app_secret": "x", "wiki_spaces": ["123"]},
        item, json.dumps(payload).encode(), raw.content_type,
    )


async def _linear():
    item, raw, _, _ = _projection_inputs("linear", NOISY_MARKDOWN, version="1")
    return await _document(
        "linear", {"workspace_slug": "acme", "api_key": "x", "team_keys": ["ENG"]},
        item, raw.body, raw.content_type,
    )


async def _jira():
    payload = {
        "id": "10012", "key": "PAY-12",
        "fields": {
            "summary": "Payroll", "description": "Payroll runs need two approvers.",
            "status": {"id": "6", "name": "Closed", "self": "https://jira.example.test/rest/api/2/status/6"},
            "priority": {"id": "2", "name": "High"}, "assignee": {"accountId": "a1", "displayName": "Ana"},
            "labels": ["payroll"], "resolution": {"id": "1", "name": "Done"}, "updated": "2026-12-10T10:00:00Z",
        },
        "renderedFields": {"description": NOISY_HTML},
        "_comments": [{"id": "501", "body": "A7 needs Two approvers.", "renderedBody": NOISY_HTML,
                       "author": {"displayName": "Ana", "key": "ana"}}],
        "_comments_included": True, "_comments_total": 1,
        "changelog": {"startAt": 0, "histories": [], "total": 0},
    }
    return await _document(
        "jira", {"base_url": "https://jira.example.test", "token": "x"},
        _item("jira-PAY-12", issue_id="10012", issue_key="PAY-12"),
        json.dumps(payload).encode(), "application/json",
    )


async def _github_repo():
    return await _document(
        "github_repo", {"repo_url": "https://github.com/acme/pay", "token": "x"},
        _item("github-repo-guide", repo_url="https://github.com/acme/pay", repo_owner="acme", repo_name="pay", repo_ref="main",
              relative_path="docs/guide.md", file_lineage_id="file-77"),
        NOISY_MARKDOWN.encode(), "text/markdown",
    )


async def _local_markdown():
    item = _item("local-guide", vault_id="vault-a", relative_path="docs/guide.html")
    item.content_type = "text/html"
    return await _document("local_markdown", {"vault_path": "/vault"}, item, NOISY_HTML.encode(), "text/html")


async def _documentation_website():
    page = f'<html><head><title>Payroll guide</title></head><body><main>{NOISY_HTML}</main></body></html>'
    return await _document(
        "documentation_website", {"base_url": "https://docs.example.test"},
        _item("web-page-guide", canonical_url="https://docs.example.test/guide"),
        page.encode(), "text/html",
    )


async def _notion():
    page = "1f3c2a4b5d6e4f708a9b0c1d2e3f4a5b"
    envelope = {
        "notion_raw": 1, "markdown": NOISY_MARKDOWN,
        "properties": [{"name": "Rule", "type": "rich_text", "value": "A7 needs Two approvers."}],
        "truncated": False, "unknown_not_found": 0,
    }
    return await _document(
        "notion", {"token": "x", "root_pages": [page]},
        _item(f"notion-{page}", page_id=page, parent_page_id="9c0d1e2f3a4b4c5d8e6f7a8b9c0d1e2f",
              parent_kind="database"),
        json.dumps(envelope).encode(), "application/json",
    )


async def _teams():
    item = _item("teams-window-1", conversation_id="conv-1", window_id="teams-window-1")
    # A message collected before canonical Markdown keeps the HTML lists and tables it was stored with.
    stored = "Payroll runs need two approvers.\n\n<ol start=\"3\"><li><span style=\"x\">A7</span></li></ol>\n\n" \
             "| Code   | Rule   |\n| --- | --- |\n| A7     | Two    |"
    payload = teams_unit_payload(
        [{"id": "m1", "from": "Ana", "content": stored, "time": "2026-12-10T10:00:00Z"}],
        conversation_id="conv-1", provider_key="teams-window-1",
    )
    raw = RawContent(item=item, body=json.dumps(payload).encode(), content_type="application/json")
    return project_source_item(
        source_id="src", source_type="teams", run_id="r1", item=item, raw=raw,
        normalized=NormalizedContent(item=item, markdown_body=""),
    )


SAMPLES = {
    "confluence": _confluence,
    "feishu": _feishu,
    "jira": _jira,
    "linear": _linear,
    "github_repo": _github_repo,
    "local_markdown": _local_markdown,
    "documentation_website": _documentation_website,
    "notion": _notion,
    "teams": _teams,
}


def _texts(value: object, pointer: str = "") -> Iterator[tuple[str, object]]:
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _texts(child, f"{pointer}/{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _texts(child, f"{pointer}/{index}")
    else:
        yield pointer, value


def _stored_texts(projection) -> Iterator[tuple[str, str]]:
    for revision in projection.observation_revisions:
        profile = revision.evidence_profile
        if profile is None or profile.name == "binary-artifact" or profile.name == "unit-identity":
            continue
        if profile.name != "canonical-record":
            yield revision.observation_id, revision.content
            continue
        record = json.loads(revision.content)
        for pointer, value in _texts(record):
            # The provider's own native value is kept beside the stored text, never read.
            if pointer.startswith(("/native_", "/attachments", "/author/", "/from/")):
                continue
            yield f"{revision.observation_id}{pointer}", value


def test_every_registered_source_type_has_a_sample() -> None:
    assert set(SAMPLES) == {descriptor.source_type for descriptor in registered_source_types()}


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type", sorted(SAMPLES))
async def test_stored_body_text_is_canonical_markdown(source_type: str) -> None:
    projection = await SAMPLES[source_type]()
    texts = list(_stored_texts(projection))
    assert texts, f"{source_type} stored no text"
    joined = "\n".join(value for _, value in texts if isinstance(value, str))
    for where, value in texts:
        assert not isinstance(value, dict), f"{where} stores an object, not its display value: {value!r}"
        if not isinstance(value, str):
            continue
        tokens = _md.parse(value)
        html = [token.content for token in tokens if token.type == "html_block"] + [
            child.content for token in tokens if token.children for child in token.children
            if child.type == "html_inline"
        ]
        assert not html, f"{where} stores HTML: {html}"
        assert not re.search(r'\b(style|class)=["\']', value), f"{where} stores an attribute"
        for token in tokens:
            if token.type == "table_open" and token.map:
                rows = value.splitlines()[token.map[0]:token.map[1]]
                assert not any(re.search(r"\S {2,}\||\| {2,}\S", row) for row in rows), f"{where} pads a table"
    assert any(word in joined for word in AUTHORED), f"{source_type} lost the authored text"


ADMONITION = '# Payroll guide\n\n!!! warning "Cutoff"\n\n    Submit before Friday.\n'


async def _authored_admonition(source_type: str) -> object:
    """A Markdown file, or a page's published Markdown, that holds a MkDocs admonition."""

    if source_type == "github_repo":
        config = {"repo_url": "https://github.com/acme/pay", "token": "x"}
        item = _item("github-repo-guide", repo_url="https://github.com/acme/pay", repo_owner="acme",
                     repo_name="pay", repo_ref="main", relative_path="docs/guide.md", file_lineage_id="file-77")
    elif source_type == "local_markdown":
        config = {"vault_path": "/vault"}
        item = _item("local-guide", vault_id="vault-a", relative_path="docs/guide.md")
        item.content_type = "text/markdown"
    else:
        config = {"base_url": "https://docs.example.test"}
        item = _item("web-page-guide", canonical_url="https://docs.example.test/guide")
    return await _document(source_type, config, item, ADMONITION.encode(), "text/markdown")


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type", ["github_repo", "local_markdown", "documentation_website"])
async def test_an_admonition_an_author_wrote_is_stored_as_a_labelled_container(source_type: str) -> None:
    projection = await _authored_admonition(source_type)

    joined = "\n".join(value for _, value in _stored_texts(projection) if isinstance(value, str))

    assert "> **Warning:** Cutoff\n>\n> Submit before Friday." in joined
    assert "!!!" not in joined


@pytest.mark.asyncio
async def test_admonition_syntax_in_a_chat_message_is_stored_as_typed() -> None:
    item = _item("teams-window-1", conversation_id="conv-1", window_id="teams-window-1")
    payload = teams_unit_payload(
        [{"id": "m1", "from": "Ana", "content": "!!! warning \"Cutoff\"\n\n    Submit before Friday.",
          "time": "2026-12-10T10:00:00Z"}],
        conversation_id="conv-1", provider_key="teams-window-1",
    )
    raw = RawContent(item=item, body=json.dumps(payload).encode(), content_type="application/json")
    projection = project_source_item(
        source_id="src", source_type="teams", run_id="r1", item=item, raw=raw,
        normalized=NormalizedContent(item=item, markdown_body=""),
    )

    joined = "\n".join(value for _, value in _stored_texts(projection) if isinstance(value, str))
    assert '!!! warning "Cutoff"' in joined
    assert "**Warning:**" not in joined
