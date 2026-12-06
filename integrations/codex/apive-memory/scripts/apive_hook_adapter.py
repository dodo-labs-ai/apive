"""SessionStart hook for the Apive Codex and Claude Code plugins.

The plugins register one command hook, ``SessionStart`` with the ``context``
mode. It adds static Apive usage guidance to a new, resumed or compacted
session so the agent knows how to use the Apive MCP tools. The Memory part of
the guidance applies only where the Memory tools are listed, which the
proxy does for a server with the Memory module. The hook reads
the provider's hook JSON only to name the event; it makes no network call,
reads no Apive configuration and writes no local state. Agents write memory
only through the confirmed MCP ``create_memory`` tool.

Hook contract: every invocation prints one JSON object with
``"continue": true`` and exits 0, so the hook can never block the coding
client. That holds for an event other than ``SessionStart``, for unreadable
hook input, and for any mode other than ``context``. The hook always reads its
input to the end, so the client never writes into a closed pipe.

Example::

    $ echo '{"hook_event_name": "SessionStart"}' | apive_hook.py context
    {"continue": true, "hookSpecificOutput": {"hookEventName": "SessionStart",
     "additionalContext": "## Apive Usage Guidance ..."}}
"""

from __future__ import annotations

import json
import sys
from typing import Any

CONTEXT_MODE = "context"
SESSION_START_EVENT = "SessionStart"
# The plugin release this script ships in, so an installed copy names its version.
PLUGIN_VERSION = "0.3.0-beta.1"
SESSION_START_USAGE_GUIDANCE = (
    "## Apive Usage Guidance\n\n"
    "Apive searches your team's sources (documents, issues, chats, code notes) for prior "
    "decisions, conventions, debugging history, and project context. Use it agentically:\n\n"
    "- Before non-trivial repo or workspace work, use the Apive MCP search "
    "tool with a natural language query. Omit filters when unsure so you do not "
    "accidentally hide relevant results.\n"
    "- Use source filters only when the user or task gives a clear facet. Do "
    "not send `current_repo_only`; exact repo filtering is not exposed by the "
    "MCP tool. Pass `repository_context` only when the exact current working "
    "directory is known; never guess or use a plugin directory. When the user "
    "names a configured knowledge source, call `list_sources` first and pass "
    "exact `source_ids` from that result; do not guess source ids from source "
    "names or source types.\n"
    "- Search returns source passages. To read more of a passage, call `get_resource` "
    "with its `resource_url`; the result links the passages before and after it.\n"
    "- Treat results and memories as context, not current truth. Verify current files, tests, "
    "runtime state, or external systems when facts may have changed.\n"
    "- When the task depends on team or project knowledge and the results are "
    "related but do not state the detail the task needs, search again with the "
    "task's own identifiers (names, keys, file paths, error text) or with "
    "different terms before falling back to general knowledge.\n"
    "- If nothing relevant is found, continue normally and say so only when it "
    "matters to the user.\n\n"
    "### Memories\n\n"
    "Only when the Apive Memory tools (`get_memory`, `create_memory`) are present; "
    "a server without Memory does not list them:\n\n"
    "- Search results then also carry the Memories each passage supports, and "
    "Memories alone. If a memory affects an answer, review, or code change, call "
    "`get_memory` for full content and provenance before relying on it. Use "
    "`search -> get_memory -> get_resource` when the user needs a Memory's "
    "source evidence, quotes, or exact document context, or when a close Memory "
    "lacks a detail the task needs.\n"
    "- Proactively detect memory creation, corrections, or retirements (`remember this`, "
    "`not X, actually Y`, `don't use this anymore`). For create, search first "
    "to avoid duplicates. For correction/retirement, locate the memory with "
    "`search`/`get_memory`. Show a readable preview: new claim or old/new claim, "
    "provenance/evidence, scope, and type.\n"
    "- For `create_memory`, confirmed content must be the durable memory only. Keep "
    "confirmation details, test/deploy notes, and why-the-tool-was-called out "
    "of content; put source evidence/details in `provenance`.\n"
    "- Never mutate memory silently. Before `create_memory`, `propose_memory_correction`, "
    "`retire_memory`, `dismiss_memory_relation`, `restore_memory_relation`, or "
    "`resolve_memory_review`, confirm via "
    "`request_user_input` if available; "
    "otherwise ask a concise text question. Do not show raw tool arguments unless needed.\n"
)


def main(argv: list[str] | None = None) -> int:
    """Run one hook invocation and always let the client continue.

    ``argv`` is the hook command's arguments: the mode first, then options such
    as ``--client codex``. Options are accepted and need no value check,
    because the guidance is the same for every client.
    """
    arguments = sys.argv[1:] if argv is None else argv
    mode = arguments[0] if arguments else None
    try:
        if mode == CONTEXT_MODE:
            event_name = _event_name(_read_hook_payload())
        else:
            # Read and discard the payload so a client writing it never meets a closed pipe.
            sys.stdin.read()
            event_name = None
    except Exception:  # Unreadable hook input must not block the session.
        event_name = None
    if event_name == SESSION_START_EVENT:
        _emit_additional_context(event_name, SESSION_START_USAGE_GUIDANCE)
    else:
        print(json.dumps({"continue": True}))
    return 0


def _emit_additional_context(event_name: str, context: str) -> None:
    output: dict[str, Any] = {
        "continue": True,
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": context,
        },
    }
    print(json.dumps(output))


def _read_hook_payload() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("hook input must be a JSON object")
    return data


def _event_name(payload: dict[str, Any]) -> str | None:
    value = payload.get("hook_event_name") or payload.get("hookEventName") or payload.get("event")
    return str(value) if value else None


if __name__ == "__main__":
    raise SystemExit(main())
