# Architecture overview

Apive is a self-hosted service that syncs a team's documents, tickets and chat,
splits them into source passages and serves passage search to agents over MCP.
This page names the parts and follows the data between them, for people who run
Apive or contribute to it.

Memory, the short source-cited facts that a model writes and keeps current, is
a module of Apive Cloud since 0.4. The open-source core declares the seams it
plugs into (a derivation consumer of sync, a search corpus, module workers and
routers); the open-source edition wires none of them.
[Upgrading to 0.4](upgrading-to-0.4.md) says what that changed.

## Components

| Component | What it does | Code |
| --- | --- | --- |
| API service | A FastAPI application that owns sources, sync, search and settings | `src/apive/server` |
| Source connectors | One per source type, registered through a descriptor that shared code reads. The code calls a connector a *gene*. Each fetches documents and hands them over in one common form | `src/apive/genes`, `src/apive/source_types` |
| Pipeline | Stores each document revision, splits its current text into source passages, and keeps them in line with the source as it changes | `src/apive/pipeline` |
| Storage | SQLite for documents, passages and sync state, with FTS5 for keyword search, and Chroma for vectors | `src/apive/storage` |
| Retrieval | Ranks source passages by a vector and a keyword channel and fuses them into one list | `src/apive/retrieval` |
| Agent plugins | Claude Code and Codex plugins. A `SessionStart` hook adds Apive usage guidance, and a local MCP proxy forwards tool calls to the API | `integrations` |
| Local daemon | Runs on your computer: reads the Sources that run there with their own connector (a local folder, or Jira, GitHub and wiki Sources set to run on My computer) and Teams chats, and hands what it read to the API | `src/apive/local_agent` |
| Admin UI | The web UI for sources, projects and settings, served at `/` by `admin` | `admin` |

## How data moves

1. **Capture.** A connector syncs documents on demand or on a schedule. Each
   run fetches what changed since the last one and finds what is gone.
2. **Index.** Each document's current text is split into source passages.
   A changed document's passages are replaced, and a removed document's are
   deleted. With an embedding model, each passage also gets a vector.
3. **Recall.** An agent calls `search` for source passages, best first, and
   `read_document` with a result's `id` to read the document around it.
   `read_document` also takes a page's own address, such as a wiki page or an
   issue: each source type normalises its addresses, so a link copied from a
   browser finds the stored copy. It never fetches the page. `list_sources`
   names the Sources a search can be limited to.

## Deployment

The primary open-source installation runs natively on the host with
`uv tool install --python 3.12 apive` and `apive web`, serving both the
bundled admin UI and the API from one loopback process on `127.0.0.1:8765`
(or as a managed `launchd`/`systemd` user service via `apive web install`).
Docker Compose (`docker compose up`) remains supported as an alternative,
starting two containers (the API and the admin UI) with one data volume. Both
deployments serve a single user in one workspace named `local`, have no
authentication and bind to `127.0.0.1`.

Settings offers an optional embedding model for semantic search.
Keyword search runs locally without a model. Your agent generates the answer.

The vectors of all passages form one index, built with one embedding model and
recorded with a fingerprint of that model's settings and vector length.
Vectors are read and written only by the model the index was built with.
Changing the embedding model rebuilds the index from the passages in SQLite
and switches to it in one step; the [quickstart](quickstart.md#changing-the-embedding-model)
describes the procedure.

## Adding a source

A source type is two pieces: a connector (a Gene) in `src/apive/genes`, and
a descriptor in `src/apive/source_types`. Every connector describes itself
and its configuration fields, authenticates, discovers the content in scope,
fetches each item and normalizes it into the common form
(`src/apive/genes/base.py`). The module docstrings named below are the
full guide, and the existing connectors are the reference.

**Choose the family.** The Gene's base class decides how a sync run collects
the source and how it learns that something is gone:

- `DocumentGene` (`genes/document_gene.py`) is for a provider whose items have
  their own identifiers and can be listed: pages, issues, files. Each run
  fetches the items changed since the last run, then lists the configured
  scope to find the Documents that are gone. Confluence, Jira, GitHub and local
  folders work this way.
- `ConversationGene` (`genes/conversation_gene.py`) is for messages in channels
  and chats. The shared conversation layer (`src/apive/conversations`) cuts
  messages into thread and window Units and decides what to remove. The
  connector supplies a provider that implements the port in
  `conversations/port.py`. Teams works this way.

Every source type has a Gene of exactly one of the two; startup refuses a
type whose Gene subclasses neither.

**Write the descriptor.** A `SourceTypeDescriptor` (`source_types/descriptor.py`)
holds every fact shared code needs about the type: its Gene, the configuration
fields that name the provider and those that define the scope (with
`scope_defaults` and `canonical_scope`), how items project into Units and
Evidence, secret fields and configuration checks, the executors its
acquisition can run on (`executors`: the server, a device, or both) and the
configuration fields that name a folder on the device
(`device_location_fields`), and, for a conversation type, its provider, the
factory that opens it and whether the local daemon collects it. Each built-in type has a module in `source_types` that exports
`DESCRIPTOR`, and `source_types/__init__.py` registers it. Shared code reads the
descriptor and never branches on a source type name, so a new type adds no
`if` elsewhere.

**Describe the form.** The Gene's `config_schema()` is the whole setup form;
the admin UI draws it without per-type code, and the server checks every saved
configuration against it (`source_types/form.py`). Group fields, each group
with a `purpose`: `connection` to reach the provider, `content` to choose what
to collect, `options` for settings with working defaults. The setup has three
steps: the `connection` groups, with the descriptor's `namespace_fields` first;
the `content` groups, then the `options` groups; and the Source's details. Give a `select`
field labelled `choices`. Show a field or a choice only for some modes with
`visible_when`, a list of `ConfigCondition(field, values)` on an earlier
`select` field; `required` then means required while visible. Name an
interactive control with `widget`, or a panel on a group with `panels`. A
blank field reads the descriptor's `scope_defaults` entry, then its declared
`default`, so declare a mode's default as the value the connector already
assumes. Write any value the type infers, such as a mode a pasted URL implies,
in `normalize_config`, so the stored configuration names it and config-check
can show it. Keep in `validate` only what a form cannot state, and raise
`SourceConfigInvalid` naming the field you refuse (`genes/toolkit/config.py`).
State what a person should see about a configuration, such as the repository a
URL names, with the descriptor's `facts`, and the name a new Source is offered
with its `suggested_name`.

**Choose the listing kind** (document connectors). A scope listing names every
item in the configured scope by Document id, completely and without content.
The run compares it with the Documents the source holds. Ask what defines the
scope:

- **The listing itself: existence.** An item the listing leaves out is outside
  the scope by definition, so its Document is removed. Examples: a repository
  tree, where a moved file gets a new Document id; a sitemap the site declares
  complete; pages the user lists; the files of a local folder.
- **A condition over items that exist on their own: query.** An item can stop
  matching and keep its identifier, so a Document the listing leaves out is
  removed only when `confirm_absent` asks the provider by identifier and hears
  that it is gone. Leaving the query is not deletion. Examples: a Jira JQL, a
  Confluence page tree.

When unsure, choose query: it never removes an item the provider still has.
Declare the kinds in `listing_kinds`. Answer `lists_scope(config)` for each
configuration, and answer `False` for one that cannot list completely, such as
a bounded link crawl; its sources then never remove a Document through a
listing. Override `unlisted_scope_mode(config)` to name that mode and suggest
one that lists; a scope change into such a configuration is refused with that
suggestion. `list_scope()` returns a complete listing or raises; it never returns
less. On a device the Gene runs as it does on the server, so its listing and
answers are the same; the server interprets what the device read with the
same rules.

**Startup validation.** Once every type has registered, loading `apive.genes`
checks each one against its family's contract (`genes/contract.py`). A type
that breaks it stops the service with a `SourceTypeContractError` naming the
type and the missing piece: a collecting Gene outside both families, an
unimplemented abstract method, undeclared `listing_kinds`, `lists_scope` not
declared as a class method, a query listing without `confirm_absent`,
`rediscovers_documents` without `rediscover`, a document type with no executor
or with a local daemon collection of its own, a conversation provider missing a member of the port, or
a form description that a client could not draw: a condition on a later field
or on a value the field does not offer, a repeated choice, or an unknown
widget, panel or group purpose.

**Add the contract-suite fakes.** `tests/contracts/test_document_connector_contract.py`
runs every registered document type against fakes of its provider, kept in
`tests/contracts/document_fakes/<source_type>.py`. A registered type without
that module fails the suite. The package docstring says what each fake must
answer. The suite fakes only the provider's transport, so it checks the Gene's
own paging, listing and error handling.

## Further reading

- [Quickstart](quickstart.md): setup, models, plugins, sources and the CLI.
- [API overview](api.md): the core Admin API endpoints.
- [Local repository sync](local-repo-sync.md): the local daemon and its jobs.
