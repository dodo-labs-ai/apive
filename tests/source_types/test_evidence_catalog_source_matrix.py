from __future__ import annotations
import json
from datetime import datetime, timezone
from html import escape
from apive.genes.local_markdown_gene import LOCAL_FILE_CONTENT_TYPE
from apive.models import ContentItem, NormalizedContent, RawContent
from apive.source_types import registered_source_types
from tests.support.conversation_fixture import (
    teams_unit_payload,
)
NOW = datetime(2026, 8, 12, tzinfo=timezone.utc)
OLD_RULE = "Use contextId for the first diagnostic step."
CURRENT_RULE = "Use traceId to query the current application logs."
TEXTUAL_BUILTIN_SOURCE_TYPES = (
    "confluence",
    "feishu",
    "jira",
    "linear",
    "github_repo",
    "documentation_website",
    "local_markdown",
    "notion",
    "teams",
)
def test_source_matrix_covers_every_builtin_textual_source_type() -> None:
    assert set(TEXTUAL_BUILTIN_SOURCE_TYPES) == {descriptor.source_type for descriptor in registered_source_types()}


def _projection_inputs(
    source_type: str,
    rule: str,
    *,
    version: str,
) -> tuple[ContentItem, RawContent, NormalizedContent, str]:
    extra: dict[str, object] = {}
    item_id = "doc-1"
    title = "Diagnostic guide"
    source_url = "https://example.test/doc-1"
    raw_value: object = rule
    content_type = "text/plain"
    markdown = rule
    target_observation_type = "document_content"

    if source_type == "confluence":
        item_id = "confluence-42"
        source_url = "https://confluence.example.test/pages/42"
        extra = {"page_id": "42", "space_key": "ENG"}
        raw_value = f"<p>{escape(rule)}</p>"
        content_type = "text/html"
        target_observation_type = "page_body"
    elif source_type == "feishu":
        item_id = "feishu-DocGuide"
        source_url = "https://team.feishu.cn/wiki/Guide"
        extra = {"obj_token": "DocGuide", "node_token": "Guide", "space_id": "123"}
        raw_value = {
            "feishu_raw": 1,
            "document": {"document_id": "DocGuide", "title": title, "revision_id": 1},
            "revision_id": 1,
            "mention_names": {},
            "blocks": [
                {"block_id": "DocGuide", "block_type": 1, "children": ["Text"]},
                {"block_id": "Text", "block_type": 2, "text": {"elements": [{"text_run": {"content": rule}}]}},
            ],
        }
        content_type = "application/json"
        target_observation_type = "page_body"
    elif source_type == "linear":
        issue_id = "f68a4132-c962-4b19-93be-1c2eb4027237"
        item_id = f"linear-issue-{issue_id}"
        source_url = "https://linear.app/acme/issue/ENG-42"
        extra = {"issue_id": issue_id, "identifier": "ENG-42", "team_key": "ENG"}
        raw_value = {
            "linear_raw": 1,
            "issue": {
                "id": issue_id, "identifier": "ENG-42", "team": {"key": "ENG"}, "title": title,
                "url": source_url, "updatedAt": NOW.isoformat(), "description": rule, "labels": [], "attachments": [],
            },
            "comments_included": True,
            "comments": [
                {"id": "comment-1", "body": rule, "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()},
            ],
            "truncated": False,
        }
        content_type = "application/json"
        target_observation_type = "issue_core"
    elif source_type == "jira":
        item_id = "jira-PAY-12"
        source_url = "https://jira.example.test/browse/PAY-12"
        extra = {"issue_id": "10012", "issue_key": "PAY-12"}
        raw_value = {
            "id": "10012",
            "key": "PAY-12",
            "fields": {
                "summary": "Payroll",
                "description": None,
                "status": None,
                "priority": None,
                "assignee": None,
                "labels": [],
                "resolution": None,
                "updated": "2026-08-12T10:00:00Z",
            },
            "_comments": [{"id": "501", "body": rule, "renderedBody": f"<p>{escape(rule)}</p>"}],
            "_comments_included": True,
            "_comments_total": 1,
            "changelog": {"startAt": 0, "histories": [], "total": 0},
        }
        content_type = "application/json"
        markdown = f"# PAY-12\n\n{rule}"
        target_observation_type = "comment"
    elif source_type == "github_repo":
        item_id = "github-repo-guide"
        source_url = "https://github.example.test/acme/pay/blob/main/docs/guide.md"
        extra = {
            "repo_owner": "acme",
            "repo_name": "pay",
            "repo_ref": "main",
            "relative_path": "docs/guide.md",
            "file_lineage_id": "file-77",
        }
        target_observation_type = "file_content"
    elif source_type == "documentation_website":
        item_id = "web-page-guide"
        source_url = "https://docs.example.test/guide"
        extra = {"canonical_url": source_url}
        target_observation_type = "page_content"
    elif source_type == "local_markdown":
        item_id = "local-guide"
        source_url = "file:///vault/docs/guide.md"
        extra = {"vault_id": "vault-a", "relative_path": "docs/guide.md"}
        content_type = LOCAL_FILE_CONTENT_TYPE
        target_observation_type = "file_content"
    elif source_type == "notion":
        # A database row: its body, and its properties as their own Observation.
        item_id = "notion-1f3c2a4b5d6e4f708a9b0c1d2e3f4a5b"
        source_url = "https://app.notion.com/p/1f3c2a4b5d6e4f708a9b0c1d2e3f4a5b"
        extra = {
            "page_id": "1f3c2a4b5d6e4f708a9b0c1d2e3f4a5b",
            "parent_page_id": "9c0d1e2f3a4b4c5d8e6f7a8b9c0d1e2f",
            "parent_kind": "database",
        }
        raw_value = {
            "notion_raw": 1,
            "markdown": "Runbook for the diagnostic steps.",
            "properties": [
                {"name": "Status", "type": "status", "value": "Active"},
                {"name": "Rule", "type": "rich_text", "value": rule},
            ],
            "truncated": False,
            "unknown_not_found": 0,
        }
        content_type = "application/json"
        markdown = "Runbook for the diagnostic steps."
        target_observation_type = "properties"
    elif source_type == "teams":
        item_id = "teams-window-1"
        source_url = "https://teams.example.test/conversations/conversation-1"
        extra = {
            "conversation_id": "conversation-1",
            "window_id": "window-1",
            "root_message_id": "msg-1",
        }
        raw_value = teams_unit_payload(
            [{"id": "msg-1", "content": rule, "time": "2026-08-12T10:00:00Z"}],
            conversation_id="conversation-1",
        )
        content_type = "application/json"
        markdown = "normalized Teams window"
        target_observation_type = "message"
    elif source_type != "extension_document":
        raise AssertionError(f"unsupported source fixture: {source_type}")

    item = ContentItem(
        item_id=item_id,
        title=title,
        source_url=source_url,
        last_modified=NOW,
        version=version,
        extra=extra,
    )
    body = (
        json.dumps(raw_value).encode("utf-8")
        if content_type == "application/json"
        else str(raw_value).encode("utf-8")
    )
    return (
        item,
        RawContent(item=item, body=body, content_type=content_type),
        NormalizedContent(item=item, markdown_body=markdown),
        target_observation_type,
    )


