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
PLUGIN_VERSION = "0.4.0-beta.6"
SESSION_START_USAGE_GUIDANCE = (
    "## Apive Usage Guidance\n\n"
    "Apive searches your team's sources (documents, issues, chats, code notes) for prior "
    "decisions, conventions, debugging history, and project context. Use it agentically:\n\n"
    "- Before non-trivial repo or workspace work, use the Apive MCP search "
    "tool with a natural language query. Omit filters when unsure so you do not "
    "accidentally hide relevant results.\n"
    "- Use `source_ids` only when the user or task names a source: call `list_sources` "
    "first and pass the exact ids it returns; do not guess them from source names or "
    "types. Pass `repository_context` only when the exact current working directory is "
    "known; never guess or use a plugin directory.\n"
    "- Search returns source passages: answer from their text and cite their `title` and "
    "`url`. To read more of a document, call `read_document` with a result's `id`. When the "
    "user gives a page's own address, call `read_document` with it as `url`; it reads what "
    "Apive stored and never fetches the web. A result's `attachments` are the images and "
    "files its text names; call `get_attachment` with one's `id` when what it shows matters.\n"
    "- Treat results as context, not current truth. Verify current files, tests, "
    "runtime state, or external systems when facts may have changed.\n"
    "- When the task depends on team or project knowledge and the results are "
    "related but do not state the detail the task needs, search again with the "
    "task's own identifiers (names, keys, file paths, error text) or with "
    "different terms before falling back to general knowledge.\n"
    "- If nothing relevant is found, continue normally and say so only when it "
    "matters to the user.\n"
    "- A result may show a Memory, a statement kept from the sources or the user. If one affects "
    "an answer, review, or code change, read it with `get_memory` before relying on it.\n"
    "- When the user asks to remember something, says a stored fact is wrong (`not X, actually "
    "Y`), or that it no longer applies, look for the Apive Memory tools; their descriptions say "
    "what to do. Without them, Apive keeps no Memories.\n"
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
