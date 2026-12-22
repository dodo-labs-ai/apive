# Upgrading to 0.4

Apive 0.4.0b1 is the first release of the open-source edition without Memory.
Memory, the short source-cited facts that a model extracts from your sources
and keeps current, is now a module of Apive Cloud. The open-source edition
syncs your sources and searches their passages, as it did before, and needs
no generation model.

This page says what stops, what stays, and how what you wrote is kept.

## What stops

- **Memory extraction.** A sync no longer asks a model to write Memories, so
  it needs no generation model. When upgrading from 0.4.2, update the API
  and admin UI together. The server leaves saved generation settings and
  encrypted credentials in place but no longer uses or validates them.
  Generation configuration requests now return HTTP 422. Your embedding
  settings, search index and agent plugins need no changes.
- **Memory search and reads.** Search returns source passages only. The MCP
  tools `get_memory`, `create_memory`, `propose_memory_correction`,
  `retire_memory` and the Review and Relation tools are gone from an
  open-source server; the agent plugins stop offering them when they reach
  one.
- **Relations, Review, corrections and the Memory evaluation.** The admin UI
  no longer shows the Memories, Entities, Review and Evaluation pages, and the
  CLI commands that read or change Memories answer that the server has no
  Memory.

## What stays

Sources, sync and its schedules, source passages, keyword and semantic search
over them, projects, the local daemon, recovery points and
the embedding model settings work as before. The agent plugins keep their
names (`memory@apive`), so an installed plugin keeps working; update it to
the 0.4 release. The tool `get_resource` is now `read_document`. In Apive Cloud,
`list_recent_memories` is now `list_memories`, and `search_memories` is new. If your agent's permission settings allow Apive's tools by
name, list the new names there.

## Your data

Up to 0.4.0b3 the upgrade runs no destructive migration: the Memory tables
keep their rows, search no longer reads them, and a sync keeps them following
your sources, as it did. The Memory vectors stay in the vector index until 0.4
rebuilds it, after you change the embedding model or start a rebuild in
Settings: the new index holds source passages only, and the old one is
deleted with its Memory vectors.

The release after 0.4.0b3 removes the Memory tables. The first time it opens
the database, it takes a recovery point, writes every Memory to an export
folder beside the database, and then drops the Memory tables. It logs how
many Memories it removed and where the export is. A database without
Memories is not exported, and a later start finds nothing to remove.

That release opens only a database at schema 138, the schema 0.4.0b3 leaves.
An older database must be opened once with 0.4.0b3 first; the release after
it refuses to start on it and says so, without changing it.

Most Memories came from your sources, whose text is still searchable as
passages, so nothing is lost by removing them. What cannot be derived again
is what you wrote or decided: Memories you or an agent created, corrections,
and Review decisions. The export keeps them.

## The Memory export

The export is in `memory-export/<UTC time>/` in the directory that holds the
database: with Docker Compose, in the `apive-data` volume. To copy it out:

```bash
docker compose cp api:/data/memory-export ./memory-export
```

The folder holds:

- `memories.jsonl`: one JSON object per Memory, oldest first, with its type,
  content, status, visibility, owner, project, origin, Sources, Evidence
  references, Relations and Review decisions. Each object names the export
  format in its `schema` field, `apive.memory-export/1`.
- `hand-made/<id>.md`: each active Memory that you or an agent wrote, or a
  correction you made, as Markdown with a small front matter block.

To search your hand-made notes again, add the `hand-made` folder as a
[Local Repository](local-repo-sync.md) Source. Its files then become source
passages like any other document.

## Staying on Memory

The last release with Memory, `0.3.0b1`, stays installable under Apache-2.0,
and its tag `apive-v0.3.0b1` stays in this repository. It gets no further
fixes. To stay on it, check out that tag instead of the latest release, or
install it with `pipx install apive==0.3.0b1`.

0.4.0b1 applies no schema migration, so 0.3.0b1 opens the data it leaves as
long as 0.4 has not rebuilt the vector index. After a rebuild, 0.3.0b1 cannot
open the index, which no longer holds Memory vectors. While the index still
holds them, Settings warns beside each rebuild action: the search index's own,
and the one a validated embedding model waits for. `apive maintenance reindex`
says so too, and `--apply` refuses until you add `--drop-earlier-vectors`. If
you may go back, stop Apive and copy its data directory before you upgrade or
rebuild (with Docker Compose, the `apive-data` volume), and restore that copy
to go back. A rebuild runs in the server while it serves,
so it takes no recovery point of its own. A release refuses to start on data that a newer release has upgraded, so after
a later release that migrates the data, going back means restoring the
recovery point taken before that upgrade, as
[Restoring a recovery point](quickstart.md#restoring-a-recovery-point)
describes.

For Memory with a team, hosted for you, join the
[Team Cloud Edition waitlist](https://github.com/dodo-labs-ai/apive/discussions/13).
