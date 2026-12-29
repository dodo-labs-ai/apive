"""A Linear issue and its ordered discussion, read from one stored snapshot."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from apive.pipeline.canonical_markdown import canonicalize_markdown
from apive.source_adapters.contracts import (
    CanonicalRecordField,
    CanonicalRecordSchema,
    RecordSection,
    _canonical_json,
    _NativeProjection,
    _ObservationInput,
    _unit_title,
    _UnitEndpoint,
    canonical_record_profile,
)
from apive.sources.projection import ProjectionCoverage, SourceRelationType
from apive.sources.time import parse_source_time

_ISSUE_FRAME = (("/identifier", "Issue"), ("/issue_id", "Issue ID"), ("/team", "Team"))
_FIELDS = (
    "/title",
    "/state",
    "/priority",
    "/assignee",
    "/creator",
    "/project",
    "/milestone",
    "/cycle",
    "/labels",
    "/due_date",
    "/estimate",
    "/parent",
    "/links",
)
_COMMENT_FRAME = (
    ("/issue_identifier", "Issue"),
    ("/author_name", "Comment author"),
    ("/created_at", "Comment created"),
    ("/edited_at", "Comment edited"),
    ("/reply_to", "Reply to"),
)

ISSUE_SCHEMA = CanonicalRecordSchema(
    name="linear-issue-core",
    version=1,
    framing_fields=_ISSUE_FRAME,
    fields=(
        *(CanonicalRecordField(pointer, contextual=True) for pointer, _ in _ISSUE_FRAME),
        *(CanonicalRecordField(pointer, label=pointer[1:].replace("_", " ").capitalize()) for pointer in _FIELDS),
        CanonicalRecordField("/description", nested_profile="markdown-structural", nested_profile_version=2),
    ),
    sections=(RecordSection(_FIELDS, name="Issue fields"), RecordSection(("/description",), name="Description")),
)
COMMENT_SCHEMA = CanonicalRecordSchema(
    name="linear-comment",
    version=1,
    framing_fields=_COMMENT_FRAME,
    fields=(
        *(
            CanonicalRecordField(pointer, contextual=True, governs_interpretation=pointer != "/edited_at")
            for pointer, _ in _COMMENT_FRAME
        ),
        CanonicalRecordField("/body", nested_profile="markdown-structural", nested_profile_version=2),
    ),
    sections=(RecordSection(("/body",), name="Comment"),),
)
CANONICAL_RECORD_SCHEMAS = {(schema.name, schema.version): schema for schema in (ISSUE_SCHEMA, COMMENT_SCHEMA)}
CURRENT_OBSERVATION_PROFILES = {
    "issue_core": canonical_record_profile(ISSUE_SCHEMA.name, ISSUE_SCHEMA.version),
    "comment": canonical_record_profile(COMMENT_SCHEMA.name, COMMENT_SCHEMA.version),
}


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _records(value: object, field: str) -> bool:
    return isinstance(value, list) and all(isinstance(row, dict) and _text(row.get(field)) for row in value)


def _optional_text(record: dict, *keys: str) -> bool:
    return all(record.get(key) is None or isinstance(record[key], str) for key in keys)


def _named_fields(record: dict, *keys: str) -> bool:
    return all(
        value is None or isinstance(value, dict) and _optional_text(value, "name", "displayName")
        for value in (record.get(key) for key in keys)
    )


def linear_envelope(native: object, item_id: str) -> dict[str, Any]:
    """Validate the same version, identity and coverage evidence for replay and projection."""
    if not isinstance(native, dict) or type(native.get("linear_raw")) is not int or native["linear_raw"] != 1:
        raise ValueError("Linear requires a version 1 envelope.")
    issue, comments = native.get("issue"), native.get("comments")
    if (
        not isinstance(issue, dict)
        or not all(_text(issue.get(field)) for field in ("id", "identifier", "title", "url"))
        or item_id != f"linear-issue-{issue['id']}"
        or not isinstance(issue.get("team"), dict)
        or not _text(issue["team"].get("key"))
        or parse_source_time(issue.get("updatedAt")) is None
        or (issue.get("trashed") is not None and issue["trashed"] is not False)
        or "description" not in issue
        or not _optional_text(issue, "description", "priorityLabel", "dueDate")
        or not _named_fields(issue, "state", "assignee", "creator", "project", "projectMilestone", "cycle")
        or (issue.get("estimate") is not None and type(issue["estimate"]) not in (int, float))
        or (issue.get("cycle") and type(issue["cycle"].get("number")) not in (int, float))
        or not _records(issue.get("labels"), "name")
        or not _records(issue.get("attachments"), "url")
        or not all(_optional_text(card, "title") for card in issue["attachments"])
        or "comments" in issue
        or not isinstance(native.get("truncated"), bool)
        or not isinstance(native.get("comments_included"), bool)
        or not _records(comments, "id")
        or (comments and not native["comments_included"])
    ):
        raise ValueError(f"Linear returned an invalid or incomplete issue envelope for {item_id}.")
    parent = issue.get("parent")
    if parent is not None and (
        not isinstance(parent, dict) or not _text(parent.get("identifier")) or not _optional_text(parent, "id", "title")
    ):
        raise ValueError("Linear returned an invalid parent issue.")
    seen = {f"{issue['id']}:core"}
    for comment in comments:
        if (
            comment["id"] in seen
            or not isinstance(comment.get("body"), str)
            or not _named_fields(comment, "user", "botActor", "externalUser")
            or (comment.get("parent") is not None and not _records([comment["parent"]], "id"))
            or not _optional_text(comment, "editedAt")
            or parse_source_time(comment.get("createdAt")) is None
            or parse_source_time(comment.get("updatedAt")) is None
        ):
            raise ValueError(f"Linear returned an invalid or duplicate comment for {item_id}.")
        seen.add(comment["id"])
    return native


def _name(record: dict | None) -> str | None:
    if record:
        return record.get("displayName") or record.get("name")
    return None


def _link(card: dict) -> str:
    title = (card.get("title") or card["url"]).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    url = quote(card["url"], safe=":/?#[]@!$&'*+,;=%")
    return f"[{title}]({url})"


def issue_record(issue: dict) -> dict:
    parent, cycle = issue.get("parent"), issue.get("cycle") or {}
    return {
        "representation": ISSUE_SCHEMA.qualified_name,
        "identifier": issue["identifier"],
        "issue_id": issue["id"],
        "team": issue["team"]["key"],
        "title": issue["title"],
        "state": _name(issue.get("state")),
        "priority": issue.get("priorityLabel"),
        "assignee": _name(issue.get("assignee")),
        "creator": _name(issue.get("creator")),
        "project": _name(issue.get("project")),
        "milestone": _name(issue.get("projectMilestone")),
        "cycle": cycle.get("name") or (str(cycle["number"]) if "number" in cycle else None),
        "labels": sorted(label["name"] for label in issue["labels"]),
        "due_date": issue.get("dueDate"),
        "estimate": str(issue["estimate"]) if issue.get("estimate") is not None else None,
        "parent": " ".join(filter(None, (parent["identifier"], parent.get("title")))) if parent else None,
        "links": [_link(card) for card in issue["attachments"]],
        "description": canonicalize_markdown(issue["description"] or ""),
    }


def comment_record(comment: dict, identifier: str) -> dict:
    return {
        "representation": COMMENT_SCHEMA.qualified_name,
        "issue_identifier": identifier,
        "author_name": _name(comment.get("user") or comment.get("botActor") or comment.get("externalUser")),
        "created_at": comment["createdAt"],
        "edited_at": comment.get("editedAt"),
        "reply_to": (comment.get("parent") or {}).get("id"),
        "body": canonicalize_markdown(comment["body"]),
    }


def project_native(*, source_id, item, native, normalized) -> _NativeProjection:
    envelope = linear_envelope(native, item.item_id)
    issue = envelope["issue"]
    uuid, identifier = issue["id"], issue["identifier"]
    core = issue_record(issue)
    previous = f"{uuid}:core"
    locator = {"issue_id": uuid, "identifier": identifier}
    observations = [_ObservationInput("issue_core", previous, _canonical_json(core), core, locator, issue["updatedAt"])]
    relations = []
    parent = issue.get("parent")
    if parent and parent.get("id"):
        relations.append(
            (
                SourceRelationType.CONTAINED_BY,
                "$unit",
                _UnitEndpoint("linear_issue", parent["id"]),
                f"{uuid}:parent",
                {},
            )
        )
    for comment in envelope["comments"]:
        key = comment["id"]
        record = comment_record(comment, identifier)
        observations.append(
            _ObservationInput(
                "comment",
                key,
                _canonical_json(record),
                record,
                {**locator, "comment_id": key},
                comment["updatedAt"],
                {"claim_evidence_scope": "atomic"},
            )
        )
        relations.append((SourceRelationType.PRECEDES, previous, key, None, {}))
        previous = key
    return _NativeProjection(
        unit_type="linear_issue",
        provider_key=uuid,
        observations=tuple(observations),
        relations=tuple(relations),
        coverage=ProjectionCoverage.PARTIAL_PROJECTION
        if envelope["truncated"]
        else ProjectionCoverage.COMPLETE_SNAPSHOT,
        locator={**locator, "url": item.source_url},
        title=_unit_title("Linear issue", ("Issue", identifier), ("Title", issue["title"])),
    )
