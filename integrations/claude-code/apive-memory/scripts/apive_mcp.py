#!/usr/bin/env python3
"""Stdlib-only MCP proxy used by Apive agent-client plugins.

The canonical source is ``src/apive/client/plugin_mcp_proxy.py``. Packaged
integration copies are generated with ``scripts/sync_plugin_mcp_proxy.py`` and
must not be edited independently.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

try:
    from .repository_context import resolve_repository_context
except ImportError:  # pragma: no cover - copied plugin package or direct file load
    try:
        from apive_repository_context import resolve_repository_context
    except ImportError:
        import importlib.util

        _repository_context_path = Path(__file__).with_name("apive_repository_context.py")
        if not _repository_context_path.exists():
            _repository_context_path = Path(__file__).with_name("repository_context.py")
        _repository_context_spec = importlib.util.spec_from_file_location(
            "apive_repository_context",
            _repository_context_path,
        )
        if _repository_context_spec is None or _repository_context_spec.loader is None:
            raise
        _repository_context_module = importlib.util.module_from_spec(_repository_context_spec)
        sys.modules[_repository_context_spec.name] = _repository_context_module
        _repository_context_spec.loader.exec_module(_repository_context_module)
        resolve_repository_context = _repository_context_module.resolve_repository_context

try:
    from .plugin_config import configured_api_token, configured_target
except ImportError:  # pragma: no cover - copied plugin package or direct file load
    try:
        from apive_plugin_config import configured_api_token, configured_target
    except ImportError:
        import importlib.util

        _config_path = Path(__file__).with_name("apive_plugin_config.py")
        if not _config_path.exists():
            _config_path = Path(__file__).with_name("plugin_config.py")
        _config_spec = importlib.util.spec_from_file_location("apive_plugin_config", _config_path)
        if _config_spec is None or _config_spec.loader is None:
            raise
        _config_module = importlib.util.module_from_spec(_config_spec)
        _config_spec.loader.exec_module(_config_module)
        configured_api_token = _config_module.configured_api_token
        configured_target = _config_module.configured_target

try:
    from .workspace_bindings import resolve_workspace_binding
except ImportError:  # pragma: no cover - copied plugin package or direct file load
    try:
        from apive_workspace_bindings import resolve_workspace_binding
    except ImportError:
        import importlib.util

        _workspace_bindings_path = Path(__file__).with_name("apive_workspace_bindings.py")
        if not _workspace_bindings_path.exists():
            _workspace_bindings_path = Path(__file__).with_name("workspace_bindings.py")
        _workspace_bindings_spec = importlib.util.spec_from_file_location(
            "apive_workspace_bindings",
            _workspace_bindings_path,
        )
        if _workspace_bindings_spec is None or _workspace_bindings_spec.loader is None:
            raise
        _workspace_bindings_module = importlib.util.module_from_spec(_workspace_bindings_spec)
        sys.modules[_workspace_bindings_spec.name] = _workspace_bindings_module
        _workspace_bindings_spec.loader.exec_module(_workspace_bindings_module)
        resolve_workspace_binding = _workspace_bindings_module.resolve_workspace_binding

DEFAULT_TIMEOUT_SECONDS = 60.0
SERVER_NAME = "apive"
SERVER_VERSION = "0.10.0"
CODEX_SANDBOX_STATE_META_CAPABILITY = "codex/sandbox-state-meta"
SERVER_INSTRUCTIONS = (
    "Local project context is optional. Apive uses negotiated request-scoped host context when "
    "available. Otherwise, when the coding host exposes an exact current working directory, pass "
    "it as repository_context.working_directory. Never guess or use a plugin/install directory. "
    "Omit it when unavailable; the operation must continue. Explicit repository_context takes "
    "precedence. Apive derives repository attribution locally and never sends the local path "
    "to the service. Workspace selection is request-scoped through the optional workspace_id "
    "tool parameter or a user-confirmed local project binding. Answer from the passages search "
    "returns; call read_document with a result's id, or with a page's own url, to read more of its "
    "document. Cite a document by its title and url."
)
AGENT_CLIENT_VALUES = ["claude-code", "codex", "mcp"]
ROOTS_LIST_REQUEST_ID = "apive-roots-list-1"
SEARCH_ALLOWED_KEYS = frozenset({"query", "source_ids", "time_range", "limit", "offset"})
SEARCH_MEMORIES_ALLOWED_KEYS = frozenset({"query", "memory_types", "limit", "offset"})
TIME_RANGE_ALLOWED_KEYS = frozenset({"start_date", "end_date"})
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PAGE_LIMIT_MAX = 50
SEARCH_LIMIT_DEFAULT = 10
LIST_MEMORIES_LIMIT_DEFAULT = 50
DOCUMENT_LIMIT_DEFAULT = 40
DOCUMENT_LIMIT_MAX = 200
LIST_MEMORIES_ALLOWED_KEYS = frozenset({"source_ids", "time_range", "memory_types", "limit", "cursor"})
READ_DOCUMENT_ALLOWED_KEYS = frozenset({"id", "url", "offset", "limit"})
# The references the Memory module issues; every other reference is the core's.
EVIDENCE_REFERENCE_PREFIX = "evd_"
# Why a server refuses a change of a Memory until its vector index is there.
VECTOR_INDEX_CODES = frozenset({"reindex_in_progress", "vector_index_missing"})
# What a server answers for a path it has no route for, such as a Memory route of a server without Memory.
NO_ROUTE_ERROR = "Not Found"
# What the server answers for a page address it does not hold or the caller may not read.
NOT_READABLE_ERROR = "not indexed or not readable"
ATTACHMENT_ID_ERROR = "the id names an attachment"
# The largest stored object returned inline; a larger attachment is saved to a file.
INLINE_MAX_BYTES = 2_000_000
# The image types a model reads; another, such as SVG, is saved as a file.
INLINE_IMAGE_TYPES = frozenset({"image/gif", "image/jpeg", "image/png", "image/webp"})
INLINE_TEXT_MAX_CHARS = 120_000
# Names the tool behind a request, so the server can count the calls of each tool.
TOOL_HEADER = "X-Apive-Tool"
MEMORY_TYPES = ("fact", "decision", "convention", "procedure")
PASSAGE_CHANNEL_PREFIX = "passage_"
MAX_DEFERRED_TOOL_CALLS = 32
_CLIENT_SUPPORTS_ROOTS = False
_PENDING_ROOTS_REQUEST_ID: str | None = None
_CLIENT_ROOT_PATHS: list[str] = []
_DEFERRED_TOOL_CALLS: list[tuple[Any, str, dict[str, Any], Any]] = []

REPOSITORY_CONTEXT_SCHEMA = {
    "type": "object",
    "description": (
        "Optional agent-host context used locally to identify the active repository and derive "
        "repository attribution. It never selects an Apive workspace, and the local path is "
        "never forwarded to Apive."
    ),
    "properties": {
        "working_directory": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Absolute current working directory or file:// URI supplied by the coding client. "
                "Do not guess or reuse an installation/plugin directory; omit repository_context "
                "when the current working directory is unavailable."
            ),
        },
    },
    "required": ["working_directory"],
    "additionalProperties": False,
}

WORKSPACE_ID_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "description": (
        "Optional workspace selected for this call. It overrides any local project binding. "
        "When omitted, Apive uses a local binding or the caller's only accessible workspace."
    ),
}

REVIEW_MANIFEST_DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "review_id": {"type": "string", "minLength": 1},
        "decision": {"type": "string", "enum": ["approve", "reject"]},
        "expected_fingerprint": {
            "type": "string",
            "minLength": 1,
            "description": "decision_fingerprint returned by list_memory_reviews or get_memory_review.",
        },
        "note": {
            "type": "string",
            "description": "Audit note; required when the selected action says requires_note=true.",
        },
        "rationale": {
            "type": "string",
            "maxLength": 2000,
            "description": "Agent explanation for the proposed decision; never grants authority.",
        },
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "risk": {"type": "string", "enum": ["low", "medium", "high"], "default": "medium"},
    },
    "required": ["review_id", "decision", "expected_fingerprint"],
    "additionalProperties": False,
}

REVIEW_MANIFEST_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["validate", "apply"]},
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "review_id": {"type": "string"},
                    "decision": {"type": "string", "enum": ["approve", "reject"]},
                    "outcome": {
                        "type": "string",
                        "enum": [
                            "ready",
                            "applied",
                            "already_applied",
                            "stale",
                            "forbidden",
                            "not_found",
                            "invalid",
                            "failed",
                        ],
                    },
                    "status": {"type": ["string", "null"]},
                    "message": {"type": ["string", "null"]},
                    "decision_label": {"type": ["string", "null"]},
                    "consequence": {"type": ["string", "null"]},
                },
                "required": [
                    "review_id",
                    "decision",
                    "outcome",
                    "status",
                    "message",
                    "decision_label",
                    "consequence",
                ],
                "additionalProperties": False,
            },
        },
        "ready": {"type": "integer"},
        "applied": {"type": "integer"},
        "already_applied": {"type": "integer"},
        "stale": {"type": "integer"},
        "forbidden": {"type": "integer"},
        "failed": {"type": "integer"},
        "validation_receipt": {"type": ["string", "null"]},
    },
    "required": ["mode", "results", "ready", "applied", "already_applied", "stale", "forbidden", "failed"],
}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_workspaces",
        "description": (
            "List workspaces accessible to the current principal. Discovery is optional; other tools resolve omitted "
            "workspace_id from a user-confirmed local project binding or a singleton workspace. "
            "If multiple workspaces exist and the project is unbound, ask which workspace to use. "
            "Never change a binding silently."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "search",
        "description": (
            "Search the team's sources. A result is a source passage (kind passage), best first. Answer from "
            "its text, cite its title and url, and call read_document with its id to read more. A Memory, a "
            "statement kept from the sources or the user, may appear on a passage when it is why the passage "
            "was found, or is outdated or in conflict, and is a result of its own (kind memory) when no "
            "current passage holds it: where statements differ, prefer the newer. For named sources, call "
            "list_sources first and pass exact source_ids. Use time_range only when explicitly requested. "
            "Send a self-contained query in the user's language; preserve identifiers and domain terms, "
            "without translation or keyword stuffing. Ranked results are not exhaustive."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Required self-contained natural-language query in the user's language. "
                        "Resolve conversational ellipsis before calling while preserving exact identifiers "
                        "and domain terms."
                    ),
                },
                "source_ids": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1},
                    "description": (
                        "Optional exact source IDs returned by list_sources. Omit to search every source; "
                        "do not guess IDs."
                    ),
                },
                "time_range": {
                    "type": "object",
                    "description": (
                        "Optional explicit date-only filter on the source's update date. Omit time_range when "
                        "the user did not ask for a date window. start_date and end_date are individually "
                        "optional; provide at least one if this object is sent. Convert phrases like 'last "
                        "week' into YYYY-MM-DD dates before calling."
                    ),
                    "properties": {
                        "start_date": {
                            "type": "string",
                            "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
                            "description": "Optional inclusive start date in YYYY-MM-DD format.",
                        },
                        "end_date": {
                            "type": "string",
                            "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
                            "description": "Optional inclusive end date in YYYY-MM-DD format.",
                        },
                    },
                    "anyOf": [{"required": ["start_date"]}, {"required": ["end_date"]}],
                    "additionalProperties": False,
                },
                "limit": {
                    "type": "integer",
                    "default": SEARCH_LIMIT_DEFAULT,
                    "minimum": 1,
                    "maximum": PAGE_LIMIT_MAX,
                    "description": "Results per page of the bounded ranked window.",
                },
                "offset": {
                    "type": "integer",
                    "default": 0,
                    "minimum": 0,
                    "description": "Position in the ranked window: next_offset of the preceding page.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "read_document",
        "description": (
            "Read the text Apive stored of a source document. Give exactly one of id, as another Apive tool "
            "returned it, and url, the page's own address at its provider, such as a wiki page, issue or "
            "repository file. It never fetches the web: a url answers only when a source you can read "
            "holds that page. A passage's id opens its document around that passage; next_offset is "
            "where to read on, and offset 0 is the start. An Evidence id opens the source as it was when "
            "the Memory was made. attachments[] lists the images and files the returned text names; "
            "get_attachment opens one. Cite title and url, never an id, which changes when the document does."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "An id from a result of another Apive tool, exactly as returned.",
                },
                "url": {
                    "type": "string",
                    "minLength": 1,
                    "description": "The document's own web address at its provider.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "First passage to read, counted from 0 at the document's start.",
                },
                "limit": {
                    "type": "integer",
                    "default": DOCUMENT_LIMIT_DEFAULT,
                    "minimum": 1,
                    "maximum": DOCUMENT_LIMIT_MAX,
                    "description": "How many passages to read. A passage is a few paragraphs.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_attachment",
        "description": (
            "Load an image or file stored with a source document, by an id from attachments[] of a search "
            "result, of read_document or of a Memory's Evidence. Text names an attachment where it stands, "
            "as an image link or as [attachment: name]; load it when what it shows matters to the answer. "
            "An image is returned as the image itself, for you to look at. Any other file, and an image "
            "too large to return, is saved on this machine and its local_path returned."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "An id from attachments[], exactly as returned.",
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "search_memories",
        "description": (
            "Search Memories alone, best first, without source passages. Call it before create_memory, so "
            "that an existing Memory is not stated twice, and to find the Memory before "
            "propose_memory_correction or retire_memory; then read it with get_memory. To answer a "
            "question, call search instead. The result is empty when no Memory matches."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "The claim or topic, self-contained and in the user's language.",
                },
                "memory_types": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "string", "enum": list(MEMORY_TYPES)},
                    "description": "Optional exact current Memory types.",
                },
                "limit": {
                    "type": "integer",
                    "default": SEARCH_LIMIT_DEFAULT,
                    "minimum": 1,
                    "maximum": PAGE_LIMIT_MAX,
                    "description": "Results per page of the bounded ranked window.",
                },
                "offset": {
                    "type": "integer",
                    "default": 0,
                    "minimum": 0,
                    "description": "Position in the ranked window: next_offset of the preceding page.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "list_memories",
        "description": (
            "List current Memories, newest first, each once, optionally within a half-open time window. It "
            "shows the current state, not a changelog: deleted and superseded Memories are not "
            "listed. Memories changed after the first page are left out of the later pages. Do not invent a "
            "query. Resolve named sources with list_sources, and follow next_cursor for more. total is the "
            "exact count."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_ids": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1},
                    "description": (
                        "Optional exact source IDs returned by list_sources. Omit for all visible active sources."
                    ),
                },
                "time_range": {
                    "type": "object",
                    "description": (
                        "Optional half-open [start_at, end_at) window. Timestamps must include "
                        "an explicit UTC offset. Omit it to list every current Memory."
                    ),
                    "properties": {
                        "date_type": {
                            "type": "string",
                            "enum": ["source_updated_at", "memory_updated_at"],
                            "default": "source_updated_at",
                        },
                        "start_at": {
                            "type": "string",
                            "format": "date-time",
                            "description": "Inclusive RFC 3339 timestamp with an explicit UTC offset.",
                        },
                        "end_at": {
                            "type": "string",
                            "format": "date-time",
                            "description": "Exclusive RFC 3339 timestamp with an explicit UTC offset.",
                        },
                    },
                    "required": ["start_at", "end_at"],
                    "additionalProperties": False,
                },
                "memory_types": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "string", "enum": list(MEMORY_TYPES)},
                    "description": "Optional exact current Memory types.",
                },
                "limit": {
                    "type": "integer",
                    "default": LIST_MEMORIES_LIMIT_DEFAULT,
                    "minimum": 1,
                    "maximum": PAGE_LIMIT_MAX,
                },
                "cursor": {
                    "type": "string",
                    "minLength": 1,
                    "description": "next_cursor of the preceding page. Reuse the same filters and window.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "list_sources",
        "description": (
            "List search-eligible sources visible to the current principal. Use before "
            "source-specific search to resolve exact source_ids; skip for broad or cross-source "
            "requests. Returns source_id, name, type and last_synced_at."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_memory",
        "description": (
            "Fetch one Memory by ID, with its content and the Evidence that supports it. Call it when a "
            "search result shows a Memory that affects the answer. evidence[].id opens the source as the "
            "Memory was made from it and document_id the current document, each with read_document, and "
            "attachments[].id an image or file, with get_attachment. Read primary and required items together; neither alone "
            "determines support. relations[]: contradicts means both statements cannot hold, so weigh both "
            "and their sources; updates means the knowledge changed over time and role older marks the "
            "outdated statement; equivalent means another source states the same. Relations never retire "
            "or hide a Memory; the user may dismiss a wrong relation (dismiss_memory_relation, with both "
            "content hashes) or correct or retire the outdated Memory. dismissed_relations[] lists "
            "dismissals in force, which restore_memory_relation undoes. A field at its usual value is left out."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string", "description": "The memory ID"},
            },
            "required": ["memory_id"],
        },
    },
    {
        "name": "create_memory",
        "description": (
            "Create a new memory when the user asks to remember or record durable knowledge, as in "
            "'remember this'. Users need not name this tool. First call search_memories to avoid duplicates, "
            "show a readable preview with the new durable claim, provenance/evidence, scope, and type, then get "
            "explicit confirmation via request_user_input if available, else a concise text question. "
            "Distill durable memory content as one self-contained claim or bounded procedure "
            "from the confirmed preview without unapproved semantic changes; do not copy the "
            "raw conversation into content. "
            "Keep provenance, confirmation details, test/deploy notes, and why-the-tool-was-called "
            "out of content; put source details in provenance. Never create memory silently."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": (
                        "One self-contained canonical durable claim or bounded procedure, distilled from "
                        "the user-confirmed readable preview. Preserve its meaning, scope, preconditions, "
                        "and required ordering without unapproved semantic changes. Do not "
                        "put confirmation details, provenance, test/deploy notes, or why-the-tool-was-called "
                        "into content; those belong in provenance or stay out of the memory."
                    ),
                },
                "provenance": {
                    "type": "string",
                    "description": (
                        "Required claim-local evidence or source context. It is stored separately from "
                        "canonical content and returned in get_memory.evidence[].items[].text. Use it for "
                        "details that explain where the memory came from or how it was verified, but "
                        "exclude secrets and raw oversized logs."
                    ),
                },
                "memory_type": {
                    "type": "string",
                    "enum": ["fact", "decision", "convention", "procedure"],
                    "default": "fact",
                },
                "repository_context": REPOSITORY_CONTEXT_SCHEMA,
                "idempotency_key": {
                    "type": "string",
                    "description": "Optional stable key for retrying the same user-confirmed create action.",
                },
            },
            "required": ["content", "provenance"],
            "additionalProperties": False,
        },
    },
    {
        "name": "retire_memory",
        "description": (
            "Retire a memory when conversation context shows it is wrong, obsolete, "
            "or should no longer be used, as in 'don't use this anymore'. Users need not name this "
            "tool. First find it with search_memories and read it with get_memory for its hash and "
            "provenance, show a readable retire preview and reason, "
            "then get explicit confirmation via request_user_input if available, else "
            "a concise text question. Never retire silently or use this for arbitrary "
            "status changes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string", "description": "The memory ID to retire."},
                "reason": {
                    "type": "string",
                    "description": "User-facing reason for retiring this memory.",
                },
                "expected_content_hash": {
                    "type": "string",
                    "description": "Content hash from get_memory used as a stale guard.",
                },
            },
            "required": ["memory_id", "reason", "expected_content_hash"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dismiss_memory_relation",
        "description": (
            "Dismiss a memory relation the user says is wrong (not a conflict, not an update, "
            "not the same). It only hides that relation until either Memory changes; it retires, "
            "corrects or hides no Memory. Users need not name this tool. First fetch the Memory with "
            "get_memory, show both statements and the relation label, then get explicit confirmation "
            "via request_user_input if available, else a concise text question. Never dismiss "
            "silently. When the user says which statement is right, propose a correction instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string", "description": "The Memory the relation was read from."},
                "counterpart_memory_id": {
                    "type": "string",
                    "description": "relations[].counterpart.memory_id from get_memory.",
                },
                "label": {
                    "type": "string",
                    "enum": ["equivalent", "updates", "contradicts"],
                    "description": "relations[].label as shown.",
                },
                "expected_content_hash": {
                    "type": "string",
                    "description": "content_hash of memory_id from get_memory, used as a stale guard.",
                },
                "counterpart_expected_content_hash": {
                    "type": "string",
                    "description": "relations[].counterpart.content_hash from get_memory.",
                },
                "note": {"type": "string", "description": "Optional user-facing reason."},
            },
            "required": [
                "memory_id",
                "counterpart_memory_id",
                "label",
                "expected_content_hash",
                "counterpart_expected_content_hash",
            ],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
        },
    },
    {
        "name": "restore_memory_relation",
        "description": (
            "Undo the dismissals of the relation between two Memories so it shows again; "
            "get_memory lists them in dismissed_relations[]. Get explicit confirmation first, "
            "via request_user_input if available, else a concise text question."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string", "description": "The Memory the dismissal was read from."},
                "counterpart_memory_id": {
                    "type": "string",
                    "description": "dismissed_relations[].counterpart.memory_id from get_memory.",
                },
            },
            "required": ["memory_id", "counterpart_memory_id"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
        },
    },
    {
        "name": "propose_memory_correction",
        "description": (
            "Propose a correction when conversation context shows a Memory should be corrected, "
            "narrowed, broadened, or superseded. The server applies the correction immediately "
            "when the current principal owns the Memory or can manage its complete active Source "
            "Support Set; otherwise it creates a Review for an authorized Source manager. Users "
            "need not name this tool; 'not X, actually Y' is enough. First find the Memory with "
            "search_memories and read it with get_memory for its hash and provenance, show a readable "
            "preview with old claim, new claim, provenance/evidence, effective scope, direct-apply-or-Review consequence, "
            "and correction reason, then get explicit "
            "confirmation via request_user_input if available, else a concise text question. "
            "Generate replacement_content from the confirmed preview without unapproved semantic "
            "changes. Keep provenance, confirmation details, test/deploy notes, and "
            "why-the-tool-was-called out of replacement_content; put source details in "
            "provenance. Never propose or apply a correction silently."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string", "description": "The memory ID to replace."},
                "replacement_content": {
                    "type": "string",
                    "description": (
                        "Canonical memory text generated from the user-confirmed readable preview; "
                        "preserve its meaning without unapproved semantic changes. Do not put "
                        "confirmation details, provenance, test/deploy notes, or why-the-tool-was-called "
                        "into replacement_content; those belong in provenance or stay out of the memory."
                    ),
                },
                "provenance": {
                    "type": "string",
                    "description": (
                        "Required evidence or source context for the correction provenance card. "
                        "Use this for details that explain where the replacement came from but "
                        "should not be used as RAG memory content."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": "User-facing reason for replacing this memory.",
                },
                "expected_content_hash": {
                    "type": "string",
                    "description": "Content hash from get_memory used as a stale guard.",
                },
                "replacement_kind": {
                    "type": "string",
                    "enum": ["revision", "supersession"],
                    "default": "supersession",
                    "description": (
                        "Use revision only when the user explicitly says this is the corrected "
                        "current version of the same knowledge. Otherwise use supersession."
                    ),
                },
            },
            "required": ["memory_id", "replacement_content", "provenance", "reason", "expected_content_hash"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
        },
    },
    {
        "name": "list_memory_reviews",
        "description": (
            "List an exact caller-visible Review queue for agent analysis. Use filters to build "
            "a bounded cohort, then inspect each presentation.actions entry and decision_fingerprint."
        ),
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["open", "pending", "stale", "approved", "rejected"],
                    "default": "open",
                },
                "origin": {"type": "string", "enum": ["memory", "lifecycle"]},
                "source_id": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_memory_review",
        "description": "Fetch full current/proposed memory details for a memory-review decision.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "review_id": {"type": "string", "description": "The memory review ID."},
            },
            "required": ["review_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "resolve_memory_review",
        "description": (
            "Resolve one Review after explicit user confirmation, via request_user_input if available, else a "
            "concise text question, using the exact action shown in presentation.actions. A decision may change Memory state. "
            "Never resolve silently and never reuse a stale decision_fingerprint."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "review_id": {"type": "string", "description": "The memory review ID."},
                "decision": {"type": "string", "enum": ["approve", "reject"]},
                "expected_fingerprint": {
                    "type": "string",
                    "description": "Current decision_fingerprint from the Review response.",
                },
                "note": {
                    "type": "string",
                    "description": "Audit note; required when the selected action says requires_note=true.",
                },
            },
            "required": ["review_id", "decision", "expected_fingerprint"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {
        "name": "validate_memory_review_decisions",
        "description": (
            "Read-only validation of a bounded Review Decision Manifest. Use this after agent "
            "analysis to detect stale fingerprints, missing notes, and authorization failures "
            "before asking the user to confirm the exact cohort."
        ),
        "annotations": {"readOnlyHint": True},
        "outputSchema": REVIEW_MANIFEST_RESPONSE_SCHEMA,
        "inputSchema": {
            "type": "object",
            "properties": {
                "decisions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 50,
                    "items": REVIEW_MANIFEST_DECISION_SCHEMA,
                },
            },
            "required": ["decisions"],
            "additionalProperties": False,
        },
    },
    {
        "name": "apply_memory_review_decisions",
        "description": (
            "Apply one previously validated Decision Manifest only after one explicit user "
            "confirmation of the displayed cohort. Each item keeps its own authorization, stale "
            "guard, atomic lifecycle path, audit, and result; this tool creates no batch state."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "decisions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 50,
                    "items": REVIEW_MANIFEST_DECISION_SCHEMA,
                },
                "validation_receipt": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Receipt returned by validating this exact manifest as the same principal.",
                },
            },
            "required": ["decisions", "validation_receipt"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
        "outputSchema": REVIEW_MANIFEST_RESPONSE_SCHEMA,
    },
]

for _tool in TOOLS:
    if _tool["name"] == "list_workspaces":
        continue
    _tool["inputSchema"]["properties"]["repository_context"] = REPOSITORY_CONTEXT_SCHEMA
    _tool["inputSchema"]["properties"]["workspace_id"] = WORKSPACE_ID_SCHEMA

# The Memory set, listed as a whole where the server has the Memory routes.
MEMORY_TOOL_NAMES = frozenset(
    {
        "search_memories",
        "list_memories",
        "get_memory",
        "create_memory",
        "retire_memory",
        "dismiss_memory_relation",
        "restore_memory_relation",
        "propose_memory_correction",
        "list_memory_reviews",
        "get_memory_review",
        "resolve_memory_review",
        "validate_memory_review_decisions",
        "apply_memory_review_decisions",
    }
)
# How long listing the tools waits to learn the server's edition: a client starting the
# proxy waits for the list, so a slow server gets the whole list instead of a stalled start.
TOOLS_LIST_DISCOVERY_TIMEOUT_SECONDS = 2.0
CORE_TOOLS: list[dict[str, Any]] = [tool for tool in TOOLS if tool["name"] not in MEMORY_TOOL_NAMES]


def _listed_tools() -> list[dict[str, Any]]:
    """The core tools, and the Memory set where the configured server has the Memory routes.

    A server whose edition cannot be learned right now gets the whole list:
    each tool call reports its own failure.
    """
    try:
        target = configured_target(discovery_timeout_seconds=TOOLS_LIST_DISCOVERY_TIMEOUT_SECONDS)
    except Exception:
        return TOOLS
    return CORE_TOOLS if getattr(target.edition, "value", target.edition) == "oss" else TOOLS


class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class ToolCallContext:
    __slots__ = ("target", "repo_identifier", "workspace_id")

    def __init__(
        self,
        target: Any,
        repo_identifier: str | None,
        workspace_id: str | None,
    ) -> None:
        self.target = target
        self.repo_identifier = repo_identifier
        self.workspace_id = workspace_id


def main() -> int:
    while True:
        envelope = _read_message()
        if envelope is None:
            return 0
        message, transport = envelope
        response = _handle_rpc_message(message)
        responses = response if isinstance(response, list) else [response]
        for item in responses:
            if item is not None:
                _write_message(item, transport)


def _handle_rpc_message(message: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]] | None:
    method = message.get("method")
    request_id = message.get("id")
    try:
        if method is None:
            return _handle_rpc_response(message)
        if method == "initialize":
            _record_client_capabilities(message)
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {
                    "tools": {"listChanged": False},
                    "experimental": {CODEX_SANDBOX_STATE_META_CAPABILITY: {}},
                },
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": SERVER_INSTRUCTIONS,
            }
            return _rpc_result(request_id, result)
        if method == "notifications/initialized":
            if _CLIENT_SUPPORTS_ROOTS and _PENDING_ROOTS_REQUEST_ID is None and not _CLIENT_ROOT_PATHS:
                return _request_client_roots()
            return None
        if method == "notifications/roots/list_changed":
            _CLIENT_ROOT_PATHS.clear()
            if _CLIENT_SUPPORTS_ROOTS:
                return _request_client_roots()
            return None
        if method == "ping":
            return _rpc_result(request_id, {})
        if method == "tools/list":
            return _rpc_result(request_id, {"tools": _listed_tools()})
        if method == "tools/call":
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            name = str(params.get("name") or "")
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            request_meta = params.get("_meta")
            if _PENDING_ROOTS_REQUEST_ID is not None and not _has_request_repository_context(arguments, request_meta):
                if len(_DEFERRED_TOOL_CALLS) >= MAX_DEFERRED_TOOL_CALLS:
                    return _rpc_error(
                        request_id,
                        -32001,
                        "Workspace context is still resolving; retry the tool call.",
                    )
                _DEFERRED_TOOL_CALLS.append((request_id, name, arguments, request_meta))
                return None
            return _tool_call_response(request_id, name, arguments, request_meta)
        if request_id is None:
            return None
        return _rpc_error(request_id, -32601, f"Method not found: {method}")
    except Exception as exc:  # pragma: no cover - defensive MCP boundary
        if request_id is None:
            return None
        return _rpc_error(request_id, -32603, f"Internal error: {exc}")


def _tool_call_response(
    request_id: Any,
    name: str,
    arguments: dict[str, Any],
    request_meta: Any = None,
) -> dict[str, Any]:
    try:
        payload = _call_tool(name, arguments, request_meta=request_meta)
        return _rpc_result(
            request_id,
            _tool_result(
                payload,
                structured=name
                in {
                    "validate_memory_review_decisions",
                    "apply_memory_review_decisions",
                },
            ),
        )
    except Exception as exc:  # pragma: no cover - defensive MCP boundary
        return _rpc_error(request_id, -32603, f"Internal error: {exc}")


def _call_tool(name: str, args: dict[str, Any], *, request_meta: Any = None) -> dict[str, Any]:
    """Call one tool; a failure is ``error`` and, when a call is likely to work, ``next_step``."""
    try:
        return _dispatch_tool(name, args, request_meta=request_meta)
    except ToolError as exc:
        return exc.payload()
    except ValueError as exc:
        if getattr(exc, "code", None) == "apive_capability_unavailable" and getattr(exc, "origin", None):
            return unavailable_error(exc, origin=exc.origin).payload()
        # A server or binding that cannot be used names its own next step; any other value is an argument's.
        next_step = getattr(exc, "next_step", None) or f"Correct the arguments and call {name} again."
        return {"error": str(exc), "next_step": next_step}


class ToolError(Exception):
    """A failed tool call as the agent reads it."""

    def __init__(self, error: str, next_step: str | None = None, **facts: Any) -> None:
        super().__init__(error)
        self.error = error
        self.next_step = next_step
        self.facts = facts

    def payload(self) -> dict[str, Any]:
        payload = {"error": self.error, **self.facts}
        if self.next_step:
            payload["next_step"] = self.next_step
        return payload


class ToolRequests:
    """The HTTP requests of one tool call: to one server and workspace; its API request names the tool."""

    def __init__(self, tool: str, target: Any, workspace_id: str | None) -> None:
        self.tool = tool
        self.target = target
        self.workspace_id = workspace_id

    def json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return _http_json(
            method, path, body, target=self.target, workspace_id=self.workspace_id, tool=self.tool,
        )

    def open(self, path: str) -> Any:
        """Open a stored object's route for reading its bytes, which the API request that named it already counts."""
        request = Request(
            _resource_url(path, target=self.target, workspace_id=self.workspace_id),
            headers=_api_headers(),
            method="GET",
        )
        return build_opener(NoRedirectHandler).open(request, timeout=DEFAULT_TIMEOUT_SECONDS)


def _dispatch_tool(name: str, args: dict[str, Any], *, request_meta: Any) -> dict[str, Any]:
    if name == "list_workspaces":
        _reject_unknown(name, args, frozenset())
        return _workspaces_result(ToolRequests(name, configured_target(), None).json("GET", "/workspaces"))
    call_context = _tool_call_context(args.get("repository_context"), request_meta=request_meta)
    workspace_id = _optional_string_arg(args, "workspace_id") or call_context.workspace_id
    api = ToolRequests(name, call_context.target, workspace_id)
    args = {key: value for key, value in args.items() if key not in {"repository_context", "workspace_id"}}
    if name == "search":
        body = _search_body(args, repo_identifier=call_context.repo_identifier)
        return _search_result(api.json("POST", "/memories/search", body))
    if name == "search_memories":
        body = _search_memories_body(args, repo_identifier=call_context.repo_identifier)
        return _search_result(api.json("POST", "/memories/search", body))
    if name == "read_document":
        return read_document(args, api)
    if name == "get_attachment":
        return get_attachment(args, api)
    if name == "list_sources":
        _reject_unknown(name, args, frozenset())
        return _sources_result(api.json("GET", "/sources/searchable"))
    if name == "list_memories":
        return _memories_result(api.json("POST", "/memories/recent", _list_memories_body(args)))
    if name == "get_memory":
        memory_id = _required_string_arg(args, "memory_id")
        return _memory_result(api.json("GET", f"/memories/{quote(memory_id, safe='')}?include_private=true"))
    if name == "create_memory":
        body = {
            "content": _required_string_arg(args, "content"),
            "provenance": _required_string_arg(args, "provenance"),
            "memory_type": _choice_arg(args, "memory_type", MEMORY_TYPES, "fact"),
            "client": _mcp_client(),
        }
        if call_context.repo_identifier:
            body["repo_identifier"] = call_context.repo_identifier
        idempotency_key = _optional_string_arg(args, "idempotency_key")
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        return _changed_memory_result(api.json("POST", "/memories/create", body))
    if name == "retire_memory":
        memory_id = _required_string_arg(args, "memory_id")
        body = {
            "reason": _required_string_arg(args, "reason"),
            "expected_content_hash": _required_string_arg(args, "expected_content_hash"),
        }
        return _changed_memory_result(api.json("POST", f"/memories/{quote(memory_id, safe='')}/retire", body))
    if name in {"dismiss_memory_relation", "restore_memory_relation"}:
        memory_id = _required_string_arg(args, "memory_id")
        counterpart_memory_id = _required_string_arg(args, "counterpart_memory_id")
        path = f"/memories/{quote(memory_id, safe='')}/relations/{quote(counterpart_memory_id, safe='')}/dismissal"
        if name == "restore_memory_relation":
            api.json("DELETE", path)
            outcome = "restored"
        else:
            body = {
                key: _required_string_arg(args, key)
                for key in ("label", "expected_content_hash", "counterpart_expected_content_hash")
            }
            note = _optional_string_arg(args, "note")
            if note:
                body["note"] = note
            api.json("POST", path, body)
            outcome = "dismissed"
        return {"memory_id": memory_id, "counterpart_memory_id": counterpart_memory_id, "outcome": outcome}
    if name == "propose_memory_correction":
        memory_id = _required_string_arg(args, "memory_id")
        body = {
            key: _required_string_arg(args, key)
            for key in ("replacement_content", "provenance", "reason", "expected_content_hash")
        }
        body["replacement_kind"] = _choice_arg(args, "replacement_kind", ("revision", "supersession"), "supersession")
        return _changed_memory_result(
            api.json("POST", f"/memories/{quote(memory_id, safe='')}/corrections/propose", body)
        )
    if name == "list_memory_reviews":
        _reject_unknown(name, args, frozenset({"status", "origin", "source_id", "limit", "offset"}))
        limit = _bounded_int_arg(args, "limit", 20, minimum=1, maximum=500)
        offset = _bounded_int_arg(args, "offset", 0, minimum=0)
        query = {
            "status": str(args.get("status") or "open"),
            "origin": _optional_string_arg(args, "origin"),
            "source_id": _optional_string_arg(args, "source_id"),
            "limit": limit,
            "offset": offset,
        }
        query_string = urlencode({key: value for key, value in query.items() if value is not None})
        return _reviews_result(api.json("GET", f"/memory-reviews?{query_string}"), offset=offset)
    if name == "get_memory_review":
        review_id = _required_string_arg(args, "review_id")
        return _review_result(api.json("GET", f"/memory-reviews/{quote(review_id, safe='')}"))
    if name == "resolve_memory_review":
        _reject_unknown(name, args, frozenset({"review_id", "decision", "expected_fingerprint", "note"}))
        review_id = _required_string_arg(args, "review_id")
        decision = _choice_arg(args, "decision", ("approve", "reject"))
        body = {"expected_fingerprint": _required_string_arg(args, "expected_fingerprint")}
        note = _optional_string_arg(args, "note")
        if decision == "reject" and not note:
            raise ValueError("note is required when decision is reject")
        if note:
            body["note"] = note
        resolved = api.json("POST", f"/memory-reviews/{quote(review_id, safe='')}/{decision}", body)
        return {"review_id": review_id, "outcome": resolved.get("status") or decision}
    if name in {"validate_memory_review_decisions", "apply_memory_review_decisions"}:
        operation = "validate" if name == "validate_memory_review_decisions" else "apply"
        body = _review_manifest_body(args, require_receipt=operation == "apply")
        return api.json("POST", f"/memory-reviews/decisions/{operation}", body)
    raise ToolError(f"Unknown tool: {name}")


def _reject_unknown(tool: str, args: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(args) - allowed)
    if unknown:
        raise ValueError(f"Unsupported {tool} parameter(s): " + ", ".join(unknown))


def _choice_arg(args: dict[str, Any], name: str, choices: tuple[str, ...], default: str | None = None) -> str:
    value = _optional_string_arg(args, name) or default
    if value not in choices:
        raise ValueError(f"{name} must be one of " + ", ".join(choices))
    return value


def _required_string_arg(args: dict[str, Any], name: str) -> str:
    value = str(args.get(name) or "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def _optional_string_arg(args: dict[str, Any], name: str) -> str | None:
    value = args.get(name)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _review_manifest_body(
    args: dict[str, Any],
    *,
    require_receipt: bool,
) -> dict[str, Any]:
    unknown = sorted(set(args) - {"decisions", "validation_receipt"})
    if unknown:
        raise ValueError("Unsupported Review manifest parameter(s): " + ", ".join(unknown))
    raw_decisions = args.get("decisions")
    if not isinstance(raw_decisions, list) or not 1 <= len(raw_decisions) <= 50:
        raise ValueError("decisions must contain between 1 and 50 items")
    allowed = {
        "review_id",
        "decision",
        "expected_fingerprint",
        "note",
        "rationale",
        "confidence",
        "risk",
    }
    normalized: list[dict[str, Any]] = []
    review_ids: set[str] = set()
    for index, raw in enumerate(raw_decisions):
        if not isinstance(raw, dict):
            raise ValueError(f"decisions[{index}] must be an object")
        item_unknown = sorted(set(raw) - allowed)
        if item_unknown:
            raise ValueError(f"Unsupported decisions[{index}] parameter(s): " + ", ".join(item_unknown))
        review_id = _required_string_arg(raw, "review_id")
        if review_id in review_ids:
            raise ValueError(f"duplicate review_id: {review_id}")
        review_ids.add(review_id)
        decision = _required_string_arg(raw, "decision")
        if decision not in {"approve", "reject"}:
            raise ValueError(f"decisions[{index}].decision must be approve or reject")
        fingerprint = _required_string_arg(raw, "expected_fingerprint")
        note = _optional_string_arg(raw, "note")
        if decision == "reject" and not note:
            raise ValueError(f"decisions[{index}].note is required when decision is reject")
        risk = str(raw.get("risk") or "medium").strip()
        if risk not in {"low", "medium", "high"}:
            raise ValueError(f"decisions[{index}].risk must be low, medium, or high")
        confidence = raw.get("confidence")
        if confidence is not None and (
            isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= float(confidence) <= 1
        ):
            raise ValueError(f"decisions[{index}].confidence must be between 0 and 1")
        item: dict[str, Any] = {
            "review_id": review_id,
            "decision": decision,
            "expected_fingerprint": fingerprint,
            "risk": risk,
        }
        for optional in ("note", "rationale"):
            value = _optional_string_arg(raw, optional)
            if value is not None:
                item[optional] = value
        if confidence is not None:
            item["confidence"] = float(confidence)
        normalized.append(item)
    body: dict[str, Any] = {"decisions": normalized}
    receipt = _optional_string_arg(args, "validation_receipt")
    if require_receipt and receipt is None:
        raise ValueError("validation_receipt is required before apply")
    if receipt is not None:
        body["validation_receipt"] = receipt
    return body


def _bounded_int_arg(
    args: dict[str, Any], name: str, default: int, *, minimum: int, maximum: int | None = None
) -> int:
    value = args.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or (maximum and value > maximum):
        bounds = f"from {minimum} to {maximum}" if maximum else f"of at least {minimum}"
        raise ValueError(f"{name} must be an integer {bounds}")
    return value


def _source_ids_arg(args: dict[str, Any]) -> list[str] | None:
    source_ids = args.get("source_ids")
    if source_ids is None:
        return None
    if (
        not isinstance(source_ids, list)
        or not source_ids
        or not all(isinstance(source_id, str) and source_id.strip() for source_id in source_ids)
    ):
        raise ValueError("source_ids must be a non-empty array of source IDs from list_sources")
    return list(dict.fromkeys(source_id.strip() for source_id in source_ids))


def _ranked_body(args: dict[str, Any], *, repo_identifier: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "query": _required_string_arg(args, "query"),
        "top_k": _bounded_int_arg(args, "limit", SEARCH_LIMIT_DEFAULT, minimum=1, maximum=PAGE_LIMIT_MAX),
        "offset": _bounded_int_arg(args, "offset", 0, minimum=0),
        "include_private": True,
        "include_superseded": False,
    }
    if repo_identifier:
        body["active_repo_identifier"] = repo_identifier
    return body


def _search_body(args: dict[str, Any], *, repo_identifier: str | None = None) -> dict[str, Any]:
    _reject_unknown("search", args, SEARCH_ALLOWED_KEYS)
    body = _ranked_body(args, repo_identifier=repo_identifier)
    source_ids = _source_ids_arg(args)
    if source_ids is not None:
        body["source_filter"] = {"source_ids": source_ids}
    if args.get("time_range") is not None:
        body["time_range"] = _validate_time_range(args["time_range"])
    return body


def _search_memories_body(args: dict[str, Any], *, repo_identifier: str | None = None) -> dict[str, Any]:
    _reject_unknown("search_memories", args, SEARCH_MEMORIES_ALLOWED_KEYS)
    body = {**_ranked_body(args, repo_identifier=repo_identifier), "memories_only": True}
    memory_types = _memory_types_arg(args)
    if memory_types is not None:
        body["memory_types"] = memory_types
    return body


def _memory_types_arg(args: dict[str, Any]) -> list[str] | None:
    memory_types = args.get("memory_types")
    if memory_types is None:
        return None
    if not isinstance(memory_types, list) or not memory_types or not all(item in MEMORY_TYPES for item in memory_types):
        raise ValueError("memory_types must contain fact, decision, convention, or procedure")
    return list(dict.fromkeys(memory_types))


def _list_memories_body(args: dict[str, Any]) -> dict[str, Any]:
    _reject_unknown("list_memories", args, LIST_MEMORIES_ALLOWED_KEYS)
    body: dict[str, Any] = {
        "page_size": _bounded_int_arg(args, "limit", LIST_MEMORIES_LIMIT_DEFAULT, minimum=1, maximum=PAGE_LIMIT_MAX),
        "include_private": True,
    }
    source_ids = _source_ids_arg(args)
    if source_ids is not None:
        body["source_ids"] = source_ids
    memory_types = _memory_types_arg(args)
    if memory_types is not None:
        body["memory_types"] = memory_types
    if "cursor" in args:
        body["cursor"] = _required_string_arg(args, "cursor")
    if args.get("time_range") is not None:
        body["time_range"] = _validate_listing_time_range(args["time_range"])
    return body


def _validate_listing_time_range(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("time_range must be an object with start_at and end_at")
    unknown = sorted(set(value) - {"date_type", "start_at", "end_at"})
    if unknown:
        raise ValueError("Unsupported time_range parameter(s): " + ", ".join(unknown))
    date_type = value.get("date_type", "source_updated_at")
    if date_type not in {"source_updated_at", "memory_updated_at"}:
        raise ValueError("time_range.date_type must be source_updated_at or memory_updated_at")
    parsed: dict[str, datetime] = {}
    normalized: dict[str, str] = {"date_type": date_type}
    for key in ("start_at", "end_at"):
        item = value.get(key)
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"time_range.{key} is required")
        text = item.strip()
        try:
            instant = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"time_range.{key} must be an RFC 3339 timestamp") from exc
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError(f"time_range.{key} must include an explicit UTC offset")
        parsed[key] = instant
        normalized[key] = text
    if parsed["start_at"] >= parsed["end_at"]:
        raise ValueError("time_range.start_at must be before end_at")
    return normalized


def _validate_time_range(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("time_range must be an object with YYYY-MM-DD date bounds")
    unknown = sorted(set(value) - TIME_RANGE_ALLOWED_KEYS)
    if unknown:
        raise ValueError("Unsupported time_range parameter(s): " + ", ".join(unknown))
    start_date = value.get("start_date")
    end_date = value.get("end_date")
    if not start_date and not end_date:
        raise ValueError("time_range requires start_date or end_date; omit time_range for no date filter")
    normalized: dict[str, str] = {}
    for key, item in (("start_date", start_date), ("end_date", end_date)):
        if item is None:
            continue
        if not isinstance(item, str) or not DATE_ONLY_RE.fullmatch(item):
            raise ValueError(f"time_range.{key} must be a YYYY-MM-DD date")
        normalized[key] = item
    if start_date and end_date and str(start_date) > str(end_date):
        raise ValueError("time_range.start_date must be on or before end_date")
    return normalized


def _active_repo_identifier() -> str | None:
    """Compatibility seam for callers/tests that override negotiated repo attribution."""
    return resolve_repository_context(root_paths=_CLIENT_ROOT_PATHS).repo_identifier


def _tool_call_context(value: Any, *, request_meta: Any = None) -> ToolCallContext:
    if value is not None:
        return _tool_call_context_from_working_directory(
            value,
            field_name="repository_context.working_directory",
            require_object=True,
        )

    sandbox_cwd = _codex_sandbox_cwd(request_meta)
    if sandbox_cwd is None:
        target = configured_target()
        resolution = resolve_workspace_binding(
            origin=target.origin,
            root_paths=_CLIENT_ROOT_PATHS,
        )
        return ToolCallContext(
            target=target,
            repo_identifier=_active_repo_identifier() or resolution.repo_identifier,
            workspace_id=resolution.workspace_id,
        )

    return _tool_call_context_from_working_directory(
        sandbox_cwd,
        field_name=f"{CODEX_SANDBOX_STATE_META_CAPABILITY}.sandboxCwd",
    )


def _tool_call_context_from_working_directory(
    value: Any,
    *,
    field_name: str,
    require_object: bool = False,
) -> ToolCallContext:
    if require_object and not isinstance(value, dict):
        raise ValueError("repository_context must be an object with working_directory")
    context = value if isinstance(value, dict) else {"working_directory": value}
    unknown = sorted(set(context) - {"working_directory"})
    if unknown:
        raise ValueError("Unsupported repository_context parameter(s): " + ", ".join(unknown))
    working_directory = context.get("working_directory")
    if not isinstance(working_directory, str) or not working_directory.strip():
        raise ValueError(f"{field_name} must be an absolute path or file:// URI")
    repository_path = _root_path({"uri": working_directory})
    if repository_path is None or not Path(repository_path).is_absolute():
        raise ValueError(f"{field_name} must be an absolute path or file:// URI")
    repository_context = resolve_repository_context(
        working_directory=working_directory,
    )
    if repository_context.state not in {"exact", "absent"}:
        raise ValueError(f"{field_name} must resolve to one local directory")
    target = configured_target()
    try:
        resolution = resolve_workspace_binding(
            origin=target.origin,
            working_directory=working_directory,
        )
    except ValueError as exc:
        raise ValueError(f"{field_name} must resolve to one existing local directory") from exc
    return ToolCallContext(
        target=target,
        repo_identifier=resolution.repo_identifier,
        workspace_id=resolution.workspace_id,
    )


def _repository_identifier_for_tool_context(value: Any) -> str | None:
    return _tool_call_context(value).repo_identifier


def _codex_sandbox_cwd(request_meta: Any) -> str | None:
    if not isinstance(request_meta, dict) or CODEX_SANDBOX_STATE_META_CAPABILITY not in request_meta:
        return None
    sandbox_state = request_meta.get(CODEX_SANDBOX_STATE_META_CAPABILITY)
    if not isinstance(sandbox_state, dict):
        raise ValueError(f"{CODEX_SANDBOX_STATE_META_CAPABILITY}.sandboxCwd must be an absolute path or file:// URI")
    sandbox_cwd = sandbox_state.get("sandboxCwd")
    if not isinstance(sandbox_cwd, str) or not sandbox_cwd.strip():
        raise ValueError(f"{CODEX_SANDBOX_STATE_META_CAPABILITY}.sandboxCwd must be an absolute path or file:// URI")
    return sandbox_cwd


def _has_request_repository_context(arguments: dict[str, Any], request_meta: Any) -> bool:
    return arguments.get("repository_context") is not None or (
        isinstance(request_meta, dict) and CODEX_SANDBOX_STATE_META_CAPABILITY in request_meta
    )


def _mcp_client() -> str:
    value = os.getenv("APIVE_MCP_CLIENT", "").strip()
    if value in AGENT_CLIENT_VALUES:
        return value
    return "mcp"


def _record_client_capabilities(message: dict[str, Any]) -> None:
    global _CLIENT_SUPPORTS_ROOTS, _PENDING_ROOTS_REQUEST_ID, _CLIENT_ROOT_PATHS
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    capabilities = params.get("capabilities") if isinstance(params.get("capabilities"), dict) else {}
    _CLIENT_SUPPORTS_ROOTS = isinstance(capabilities.get("roots"), dict)
    _PENDING_ROOTS_REQUEST_ID = None
    _CLIENT_ROOT_PATHS = []
    _DEFERRED_TOOL_CALLS.clear()


def _request_client_roots() -> dict[str, Any]:
    global _PENDING_ROOTS_REQUEST_ID
    _PENDING_ROOTS_REQUEST_ID = ROOTS_LIST_REQUEST_ID
    return {"jsonrpc": "2.0", "id": ROOTS_LIST_REQUEST_ID, "method": "roots/list"}


def _handle_rpc_response(message: dict[str, Any]) -> list[dict[str, Any]] | None:
    global _PENDING_ROOTS_REQUEST_ID, _CLIENT_ROOT_PATHS
    if message.get("id") != _PENDING_ROOTS_REQUEST_ID:
        return None
    _PENDING_ROOTS_REQUEST_ID = None
    error = message.get("error")
    if isinstance(error, dict):
        _CLIENT_ROOT_PATHS = []
    else:
        result = message.get("result") if isinstance(message.get("result"), dict) else {}
        roots = result.get("roots") if isinstance(result.get("roots"), list) else []
        _CLIENT_ROOT_PATHS = [path for item in roots if (path := _root_path(item))]
    deferred = tuple(_DEFERRED_TOOL_CALLS)
    _DEFERRED_TOOL_CALLS.clear()
    return [
        _tool_call_response(request_id, name, arguments, request_meta)
        for request_id, name, arguments, request_meta in deferred
    ] or None


def _root_path(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    uri = str(item.get("uri") or "").strip()
    if not uri:
        return None
    parsed = urlparse(uri)
    if parsed.scheme and parsed.scheme != "file":
        return None
    if parsed.scheme == "file":
        if parsed.netloc and parsed.netloc not in {"localhost", "127.0.0.1"}:
            path = f"//{parsed.netloc}{parsed.path}"
        else:
            path = parsed.path
        return unquote(path) or None
    return uri


def _result_text(payload: dict[str, Any]) -> str:
    """The text an agent reads: compact, with every script as written, never as escape sequences."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _tool_result(payload: dict[str, Any], *, structured: bool = False) -> dict[str, Any]:
    content_type = str(payload.get("content_type") or "").split(";", 1)[0].strip().lower()
    encoded = payload.get("data")
    if content_type.startswith("image/") and isinstance(encoded, str):
        metadata = {key: value for key, value in payload.items() if key != "data"}
        return {
            "content": [
                {"type": "text", "text": _result_text(metadata)},
                {"type": "image", "data": encoded, "mimeType": content_type},
            ],
            "isError": False,
        }
    is_error = "error" in payload
    result = {
        "content": [{"type": "text", "text": _result_text(payload)}],
        "isError": is_error,
    }
    if structured and not is_error:
        result["structuredContent"] = payload
    return result


def _rows(payload: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = payload.get(key)
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _set_fields(row: dict[str, Any], keys: tuple[str, ...], usual: dict[str, Any] | None = None) -> dict[str, Any]:
    """The fields of ``row`` that say something: neither unset, empty, nor at their ``usual`` value."""
    usual = usual or {}
    return {
        key: row[key]
        for key in keys
        if row.get(key) not in (None, "", [], {}) and not (key in usual and row[key] == usual[key])
    }


def _utc_second(value: Any) -> str | None:
    """A stored time as UTC to the second; a time without an offset is UTC, and a value that is no time stays."""
    if not value:
        return None
    try:
        instant = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    instant = instant if instant.tzinfo is not None else instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _without_unset(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if value is not None}


def _search_result(payload: dict[str, Any]) -> dict[str, Any]:
    results = [
        _passage_card(row) if row.get("kind") == "passage" else {"kind": "memory", **_memory_card(row)}
        for row in _rows(payload, "results")
    ]
    result: dict[str, Any] = {"results": results}
    sources = [_set_fields(row, ("source_id", "name", "type")) for row in _rows(payload, "sources")]
    if sources:
        result["sources"] = sources
    if payload.get("has_more"):
        result["next_offset"] = int(payload.get("offset") or 0) + int(payload.get("limit") or len(results))
    return result


def _passage_card(row: dict[str, Any]) -> dict[str, Any]:
    passage = row.get("passage") if isinstance(row.get("passage"), dict) else {}
    card = _without_unset({
        "kind": "passage",
        "id": passage.get("reference"),
        "title": passage.get("document_title"),
        "section": " > ".join(passage.get("section") or ()) or None,
        "text": passage.get("text"),
        "document_time": _utc_second(passage.get("document_time")),
        "url": passage.get("url"),
        "source_id": passage.get("source_id"),
        "attachments": _attachments(passage) or None,
    })
    found_by_passage = any(
        str(contribution.get("channel") or "").startswith(PASSAGE_CHANNEL_PREFIX)
        for contribution in _rows(row, "contributions")
    )
    memories = []
    for memory in _rows(row, "memories"):
        notice = _set_fields(memory, ("freshness", "relation_notice"), {"freshness": "current"})
        # A Memory is shown when it explains the result or changes how to weigh it.
        explained = {} if found_by_passage else _set_fields(memory, ("summary",))
        if notice or explained:
            memories.append({"memory_id": memory.get("memory_id"), **explained, **notice})
    if memories:
        card["memories"] = memories
    return card


def _memory_card(row: dict[str, Any]) -> dict[str, Any]:
    card = _set_fields(
        row,
        ("memory_id", "memory_type", "summary", "freshness", "status", "relation_notice", "relations"),
        {"freshness": "current", "status": "active"},
    )
    if "relations" in card:
        card["relations"] = [_relation_card(relation) for relation in card["relations"]]
    return card


def _relation_card(relation: dict[str, Any]) -> dict[str, Any]:
    """A relation as a card shows it; a counterpart already on the page is its id alone."""
    counterpart = relation.get("counterpart")
    if not isinstance(counterpart, dict):
        return relation
    return {
        **relation,
        "counterpart": _set_fields(counterpart, ("memory_id", "summary", "content_hash", "sources", "evidence_time")),
    }


def _memories_result(payload: dict[str, Any]) -> dict[str, Any]:
    return _without_unset({
        "results": [
            _without_unset({**_memory_card(row), "matched_at": _utc_second(row.get("matched_at"))})
            for row in _rows(payload, "results")
        ],
        "total": payload.get("total_candidates"),
        "next_cursor": payload.get("next_cursor") or None,
    })


def _sources_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "sources": [
            _without_unset({
                **_set_fields(row, ("source_id", "name", "type")),
                "last_synced_at": _utc_second(row.get("last_synced_at")),
            })
            for row in _rows(payload, "data")
        ]
    }


def _workspaces_result(payload: dict[str, Any]) -> dict[str, Any]:
    rows = [row for row in _rows(payload, "workspaces") if row.get("selectable", True)]
    spans_organisations = len({row.get("org_id") or row.get("org_name") for row in rows}) > 1
    keys = ("workspace_id", "name", "org_name") if spans_organisations else ("workspace_id", "name")
    return {"workspaces": [_set_fields(row, keys) for row in rows]}


def _memory_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        **_set_fields(
            payload,
            (
                "id",
                "memory_type",
                "content",
                "content_hash",
                "status",
                "relation_notice",
                "relations",
                "dismissed_relations",
            ),
            {"status": "active"},
        ),
        "evidence": [_evidence_entry(unit) for unit in _rows(payload, "evidence")],
    }


def _evidence_entry(unit: dict[str, Any]) -> dict[str, Any]:
    """One Evidence group as an agent uses it: where it comes from, what it says, and how to open it."""
    document = unit.get("document") if isinstance(unit.get("document"), dict) else {}
    attachments = []
    items = []
    for item in _rows(unit, "items"):
        # The focused presentation when the reference has one, else its source text.
        text = item.get("text") if item.get("text") is not None else item.get("excerpt")
        shown = _set_fields(item, ("role", "kind", "current"), {"kind": "text", "current": True})
        items.append({**shown, "text": text} if text else shown)
        artifact = item.get("artifact")
        if isinstance(artifact, dict) and artifact.get("reference"):
            attachments.append({"id": artifact["reference"], "name": artifact.get("filename")})
    return _without_unset({
        "id": unit.get("reference"),
        "source_id": unit.get("source_id"),
        "title": document.get("title"),
        "url": document.get("source_url") or None,
        "document_time": _utc_second(document.get("source_updated_at")),
        "document_id": document.get("reference"),
        "attachments": attachments or None,
        "current": None if unit.get("current", True) else False,
        "items": items,
    })


def _changed_memory_result(payload: dict[str, Any]) -> dict[str, Any]:
    """What a tool that changes a Memory did: its id, the outcome, and the hash the next change needs."""
    outcome = payload.get("outcome") or payload.get("status")
    return _without_unset({
        "memory_id": payload.get("memory_id"),
        "outcome": outcome,
        "replacement_memory_id": payload.get("replacement_memory_id"),
        "review_id": payload.get("review_id") if outcome == "review_created" else None,
        "content_hash": payload.get("content_hash"),
    })


_REVIEW_KEYS = (
    "id",
    "kind",
    "status",
    "source_id",
    "source_name",
    "incumbent_memory_id",
    "challenger_memory_id",
    "reason",
    "review_note",
    "replacement_kind",
    "is_stale",
    "can_decide",
    "decision_fingerprint",
    "presentation",
)


def _review_result(payload: dict[str, Any]) -> dict[str, Any]:
    review = _set_fields(payload, _REVIEW_KEYS, {"is_stale": False})
    for key in ("incumbent", "challenger"):
        if isinstance(payload.get(key), dict):
            review[key] = _review_memory(payload[key])
    related = [_review_memory(row) for row in _rows(payload, "related_challengers")]
    if related:
        review["related_challengers"] = related
    return review


def _review_memory(memory: dict[str, Any]) -> dict[str, Any]:
    return {
        **_set_fields(memory, ("id", "memory_type", "content", "status"), {"status": "active"}),
        "evidence": [_evidence_entry(unit) for unit in _rows(memory, "evidence")],
    }


def _reviews_result(payload: dict[str, Any], *, offset: int) -> dict[str, Any]:
    rows = _rows(payload, "data")
    total = payload.get("total")
    reached = offset + len(rows)
    return _without_unset({
        "reviews": [_review_result(row) for row in rows],
        "total": total,
        "next_offset": reached if rows and isinstance(total, int) and reached < total else None,
    })


def _resource_url(
    path: str,
    *,
    target: Any | None = None,
    workspace_id: str | None = None,
) -> str:
    return (target or _configured_target()).resource_url(
        path,
        workspace_id=workspace_id,
    )


def _configured_target():
    return configured_target()


def _api_headers(*, json_body: bool = False, tool: str | None = None) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if json_body:
        headers["Content-Type"] = "application/json"
    if tool:
        headers[TOOL_HEADER] = tool
    token = configured_api_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_json(
    method: str,
    path: str,
    body: dict[str, Any] | None,
    *,
    target: Any | None = None,
    workspace_id: str | None = None,
    tool: str | None = None,
) -> dict[str, Any]:
    target = target or _configured_target()
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(
        _resource_url(path, target=target, workspace_id=workspace_id),
        data=data,
        headers=_api_headers(json_body=body is not None, tool=tool),
        method=method,
    )
    try:
        with build_opener(NoRedirectHandler).open(request, timeout=DEFAULT_TIMEOUT_SECONDS) as response:
            return read_json_response(response)
    except HTTPError as exc:
        raise http_tool_error(exc, target=target) from exc
    except (OSError, URLError, HTTPException, json.JSONDecodeError) as exc:
        raise unavailable_error(exc, origin=target.origin, edition=target.edition) from exc


def read_json_response(response: Any) -> dict[str, Any]:
    """The JSON object of a response whose size and hash are what its headers say."""
    raw = response.read()
    _verify_resource_integrity(
        _lower_headers(response.headers),
        observed_size=len(raw),
        observed_sha256=hashlib.sha256(raw).hexdigest(),
    )
    return json.loads(raw.decode("utf-8")) if raw else {}


def unavailable_error(exc: Exception, *, origin: str | None = None, edition: str | None = None) -> ToolError:
    if isinstance(exc, _ResourceIntegrityError):
        return ToolError(str(exc), "Retry the transfer and verify the file on the server.")
    if not origin:
        return ToolError("Apive did not answer.", "Check the configured server and call the tool again.")
    if edition != "cloud" and urlparse(origin).hostname in {"127.0.0.1", "localhost", "::1"}:
        return ToolError(
            f"Apive did not answer at {origin}.",
            "Run `apive web` or `apive web start` on this computer and retry.",
        )
    return ToolError(
        f"Apive did not answer at {origin}.",
        f"Check connectivity and APIVE_API_TOKEN for {origin}.",
    )


def http_tool_error(exc: HTTPError, *, target: Any | None = None) -> ToolError:
    """The server's refusal as an agent reads it: its own words, and the call that is likely to work."""
    raw = exc.read().decode("utf-8", errors="replace")
    try:
        body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        body = {}
    body = body if isinstance(body, dict) else {}
    detail = body.get("detail") if body.get("detail") is not None else body.get("error")
    code = body.get("code")
    if isinstance(detail, dict):
        code = code or detail.get("code") or detail.get("error")
        detail = detail.get("message") or detail.get("reason") or code
    if isinstance(detail, list):
        detail = "; ".join(str(item.get("msg") if isinstance(item, dict) else item) for item in detail)
    error = str(detail or body.get("message") or code or f"Apive answered HTTP {exc.code}")[:1000]
    workspace_ids = body.get("workspace_ids")
    if code == "workspace_selection_required" and isinstance(workspace_ids, list):
        return ToolError(
            "workspace selection required",
            "Ask the user which workspace to use, then call again with its workspace_id.",
            workspace_ids=workspace_ids,
        )
    if error == "unknown_or_unavailable_source_id":
        return ToolError("unknown or unavailable source_ids", "Call list_sources and pass its exact source_id values.")
    if code == "workspace_not_found_or_inaccessible":
        return ToolError(error, "Call list_workspaces and pass one of its workspace_id values.")
    if code in VECTOR_INDEX_CODES:
        return ToolError(error, "Tell the user; call again once the vector index is rebuilt.")
    if exc.code == 404 and error == NO_ROUTE_ERROR:
        return ToolError("this server does not support this call", "Tell the user; calling again will not help.")
    if exc.code == 503 and code in {"safe_mode_active", "resource_guard_blocked"}:
        return ToolError(error)
    if exc.code == 401:
        if target and target.edition == "cloud":
            return ToolError(error, f"Check APIVE_API_TOKEN for Apive Cloud at {target.origin}.")
        return ToolError(error, "Ask the user to check the Apive API token.")
    if exc.code == 409:
        return ToolError(error, "Read the current state with get_memory or get_memory_review, then decide again.")
    return ToolError(error)


def read_document(args: dict[str, Any], api: Any) -> dict[str, Any]:
    """Answer one ``read_document`` call through ``api``, the :class:`ToolRequests` of the call or its equal."""
    _reject_unknown("read_document", args, READ_DOCUMENT_ALLOWED_KEYS)
    reference, url = _optional_string_arg(args, "id"), _optional_string_arg(args, "url")
    if (reference is None) == (url is None):
        raise ValueError("give exactly one of id and url")
    body: dict[str, Any] = {"id": reference} if reference is not None else {"url": url}
    body["limit"] = _bounded_int_arg(args, "limit", DOCUMENT_LIMIT_DEFAULT, minimum=1, maximum=DOCUMENT_LIMIT_MAX)
    if args.get("offset") is not None:
        body["offset"] = _bounded_int_arg(args, "offset", 0, minimum=0)
    evidence = reference is not None and reference.startswith(EVIDENCE_REFERENCE_PREFIX)
    try:
        document = api.json("POST", "/memories/evidence/read" if evidence else "/documents/read", body)
    except ToolError as exc:
        status = exc.__cause__.code if isinstance(exc.__cause__, HTTPError) else None
        if status == 404 and exc.error == NOT_READABLE_ERROR:
            raise ToolError(
                NOT_READABLE_ERROR,
                "Call search with the page's title or topic. read_document reads only what Apive has stored "
                "and never fetches a web page.",
            ) from exc
        if status == 400 and exc.error == ATTACHMENT_ID_ERROR:
            raise ToolError(ATTACHMENT_ID_ERROR, "Call get_attachment with this id.") from exc
        if status == 410:
            raise ToolError("the document changed", "Call search again and use the id of a new result.") from exc
        raise
    answer = _without_unset({
        "id": document.get("id"),
        "title": document.get("title"),
        "url": document.get("url"),
        "document_time": _utc_second(document.get("document_time")),
        "source_id": document.get("source_id"),
    })
    if attachments := _attachments(document):
        answer["attachments"] = attachments
    if document.get("text") is not None:
        answer["text"] = document["text"]
        if document.get("next_offset") is not None:
            answer["next_offset"] = document["next_offset"]
        return answer
    # A document without passages: its stored content when that is text, and its attachments.
    stored = _stored_text(document.get("resource_url"), api)
    if stored is None and not attachments:
        raise ToolError("no text is stored for this document", "Call search again and use the id of a new result.")
    return {**answer, **(stored or {})}


def _stored_text(resource_url: Any, api: Any) -> dict[str, Any] | None:
    """The stored content the server named, as text; ``None`` when it names none or it is no text."""
    path = _stored_object_path(resource_url)
    if path is None:
        return None
    try:
        with api.open(path) as response:
            return _inline_text(response)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code in {401, 503}:
            raise http_tool_error(exc, target=getattr(api, "target", None)) from exc
        raise ToolError(http_tool_error(exc).error, "Call search again and use the id of a new result.") from exc
    except (OSError, URLError, HTTPException) as exc:
        target = getattr(api, "target", None)
        raise unavailable_error(exc, origin=getattr(target, "origin", None), edition=getattr(target, "edition", None)) from exc


def get_attachment(args: dict[str, Any], api: Any, *, shows_images: bool = True) -> dict[str, Any]:
    """Answer one ``get_attachment`` call: an image as itself, any other file as a path on this machine.

    A caller that cannot show an image, such as the command line, saves every file.
    """
    _reject_unknown("get_attachment", args, frozenset({"id"}))
    reference = _optional_string_arg(args, "id")
    if reference is None:
        raise ValueError("id is required")
    try:
        attachment = api.json("POST", "/attachments/read", {"id": reference})
    except ToolError as exc:
        status = exc.__cause__.code if isinstance(exc.__cause__, HTTPError) else None
        if status == 410:
            raise ToolError(
                "the attachment changed", "Call read_document or search again and use an id from attachments[]."
            ) from exc
        raise
    answer = _without_unset({
        "id": attachment.get("id"),
        "name": attachment.get("name"),
        "title": attachment.get("title"),
        "url": attachment.get("url"),
        "source_id": attachment.get("source_id"),
    })
    path = _stored_object_path(attachment.get("resource_url"))
    if path is None:
        raise ToolError("no file is stored for this attachment", "Call read_document again and use a new id.")
    try:
        with api.open(path) as response:
            headers = _lower_headers(response.headers)
            if shows_images and _returns_as_image(headers):
                return {**answer, **_inline_image(response, headers)}
            return {**answer, **_save_object(response, str(answer.get("name") or answer.get("id") or "attachment"))}
    except HTTPError as exc:
        if exc.code in {401, 503}:
            raise http_tool_error(exc, target=getattr(api, "target", None)) from exc
        raise ToolError(
            http_tool_error(exc).error, "Call read_document or search again and use an id from attachments[].",
        ) from exc
    except (OSError, URLError, HTTPException) as exc:
        target = getattr(api, "target", None)
        raise unavailable_error(exc, origin=getattr(target, "origin", None), edition=getattr(target, "edition", None)) from exc


def _attachments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The attachments a response lists, each as the id that opens it and the name the text uses."""
    return [
        {"id": attachment["id"], "name": attachment.get("name")}
        for attachment in _rows(payload, "attachments")
        if attachment.get("id")
    ]


def _returns_as_image(headers: dict[str, str]) -> bool:
    """Whether the stored object is an image a model reads, small enough to hand over as itself."""
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    size = headers.get("content-length", "")
    return content_type in INLINE_IMAGE_TYPES and size.isdigit() and int(size) <= INLINE_MAX_BYTES


def _stored_object_path(resource_url: Any) -> str | None:
    """The API path of a stored object the server named; anything but a plain path of this API is refused."""
    prefix = "/api/v1/"
    if not isinstance(resource_url, str) or not resource_url.startswith(prefix):
        return None
    parts = [unquote(part) for part in resource_url[len(prefix):].split("/")]
    if "?" in resource_url or "#" in resource_url or any(part in {"", ".", ".."} or "/" in part for part in parts):
        return None
    return resource_url[len("/api/v1"):]


def _inline_image(response: Any, headers: dict[str, str]) -> dict[str, Any]:
    data = response.read(INLINE_MAX_BYTES + 1)
    if len(data) > INLINE_MAX_BYTES:
        raise _ResourceIntegrityError("resource is larger than its Content-Length")
    _verify_resource_integrity(headers, observed_size=len(data), observed_sha256=hashlib.sha256(data).hexdigest())
    content_type = headers.get("content-type", "application/octet-stream")
    return {"content_type": content_type, "data": base64.b64encode(data).decode("ascii")}


def _inline_text(response: Any) -> dict[str, Any] | None:
    """The stored object as text, or ``None`` when it is no text."""
    data = response.read(INLINE_MAX_BYTES + 1)
    headers = _lower_headers(response.headers)
    if not _is_text_content_type(headers.get("content-type", "application/octet-stream")):
        return None
    if len(data) > INLINE_MAX_BYTES:
        raise ToolError("the document is too large to return", "Open it at its url.")
    _verify_resource_integrity(headers, observed_size=len(data), observed_sha256=hashlib.sha256(data).hexdigest())
    text = data.decode("utf-8", errors="replace")
    if len(text) > INLINE_TEXT_MAX_CHARS:
        raise ToolError("the document is too large to return", "Open it at its url.")
    return {"text": text}


def _save_object(response: Any, reference: str) -> dict[str, Any]:
    """Stream a stored object into the artifact cache of this machine."""
    headers = _lower_headers(response.headers)
    digest = hashlib.sha256()
    observed_size = 0
    cache_root = _artifact_cache_root()
    name = _safe_cache_component(reference) or "document"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "wb", dir=cache_root, prefix=f".{name}-", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            while chunk := response.read(1024 * 256):
                digest.update(chunk)
                observed_size += len(chunk)
                handle.write(chunk)
        _verify_resource_integrity(headers, observed_size=observed_size, observed_sha256=digest.hexdigest())
        final_path = cache_root / f"{name}-{digest.hexdigest()[:16]}{_resource_suffix(headers)}"
        tmp_path.chmod(0o600)
        tmp_path.replace(final_path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    return {"local_path": str(final_path)}


class _ResourceIntegrityError(OSError):
    """A transfer whose digest or byte count disagrees with the response headers."""


def _verify_resource_integrity(
    headers: dict[str, str],
    *,
    observed_size: int,
    observed_sha256: str,
) -> None:
    """Fail closed when authoritative resource headers disagree with the stream."""

    expected_size = headers.get("content-length")
    if expected_size:
        try:
            parsed_size = int(expected_size)
        except ValueError as exc:
            raise _ResourceIntegrityError("resource response has an invalid Content-Length") from exc
        if parsed_size != observed_size:
            raise _ResourceIntegrityError("resource byte count does not match Content-Length")
    expected_sha256 = headers.get("x-content-sha256")
    if expected_sha256 and expected_sha256.strip().lower() != observed_sha256:
        raise _ResourceIntegrityError("resource SHA-256 does not match X-Content-SHA256")


def _lower_headers(headers: Any) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in headers.items()}


def _resource_suffix(headers: dict[str, str]) -> str:
    match = re.search(r'filename="?([^";]+)"?', headers.get("content-disposition", ""))
    return (Path(match.group(1)).suffix if match else "") or ".bin"


def _is_text_content_type(media_type: str) -> bool:
    normalized = media_type.split(";", 1)[0].strip().lower()
    return normalized.startswith("text/") or normalized in {
        "application/json",
        "application/xml",
        "application/xhtml+xml",
    }


def _artifact_cache_root() -> Path:
    cache_root = Path(
        os.getenv("APIVE_ARTIFACT_CACHE_DIR") or (Path.home() / ".apive-agent" / "artifacts")
    ).expanduser()
    cache_root.mkdir(parents=True, exist_ok=True)
    return cache_root


def _safe_cache_component(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-")


def _read_message() -> tuple[dict[str, Any], str] | None:
    while True:
        line = sys.stdin.buffer.readline()
        if line == b"":
            return None
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), "line"
        key, _, value = stripped.decode("ascii", errors="replace").partition(":")
        if key.lower() != "content-length":
            raise ValueError(f"unsupported MCP stdio header: {key}")
        length = int(value.strip())
        while True:
            header_line = sys.stdin.buffer.readline()
            if header_line == b"":
                return None
            if not header_line.strip():
                break
        return json.loads(sys.stdin.buffer.read(length).decode("utf-8")), "framed"


def _write_message(message: dict[str, Any], transport: str) -> None:
    payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
    if transport == "line":
        sys.stdout.buffer.write(payload + b"\n")
        sys.stdout.buffer.flush()
        return
    sys.stdout.buffer.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii"))
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def _rpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


if __name__ == "__main__":
    raise SystemExit(main())
