# API Overview

The Admin API is served by:

```bash
uv run apive api
```

The native API listens on `http://127.0.0.1:8765` by default. Use `--port` to
change the port or `--host ::1` for IPv6 loopback. The API has no login.
Keep it on this computer. Compose publishes both ports on IPv4 loopback.

## Core Endpoints

| Area | Endpoint | Purpose |
| --- | --- | --- |
| Health | `GET /api/v1/health` | Runtime and storage health |
| Sources | `GET /api/v1/sources` | List configured sources |
| Sources | `POST /api/v1/sources` | Add a source configuration |
| Sources | `POST /api/v1/sources/{source_id}/sync` | Queue or run a source sync |
| Source types | `GET /api/v1/genes/{type}/config-schema` | A source type's form: fields, labelled choices, the conditions that show them, widgets, step purposes, and the fields that cannot change after create |
| Source types | `POST /api/v1/genes/{type}/config-check` | What saving a configuration would store and refuse, without saving it: derived values, facts, field issues and a suggested name |
| Search | `POST /api/v1/memories/search` | Ranked search over Source Passages for agent MCP proxies, best first. The path keeps its earlier name; on Apive Cloud the results also carry Memories |
| Documents | `POST /api/v1/documents/read` | Read the stored text of a document the caller may read, by a search result's `reference` or by the document's own address at its provider; `offset` and `limit` count passages. It never requests the address. `attachments` lists the stored images and files the returned text names |
| Attachments | `POST /api/v1/attachments/read` | Name where the bytes of an image or file stored with a document are served, by an id from `attachments` |
| Source Units | `GET /api/v1/source-units/{source_unit_id}/artifacts` | List the artifacts one Source stored for its Unit's current revision |
| Source Units | `GET /api/v1/source-units/{source_unit_id}/artifacts/{kind}` | Fetch an explicit artifact, `normalized_markdown` or `raw_source` |
| Source Units | `GET /api/v1/source-units/{source_unit_id}/content` | Fetch the Unit's normalized source content from service storage |
| Documents | `GET /api/v1/documents/{doc_id}/artifacts`, `.../artifacts/{kind}`, `.../content` | The same reads for the newest copy of the Document stored by a Source the caller can read |
| Model settings | `GET /api/v1/model-settings` | The generation and embedding models in use and being edited; never a key. The open-source edition uses only the embedding model |
| Model settings | `PUT /api/v1/model-settings/{kind}/candidate` | Save an edit to a model without putting it to use |
| Model settings | `POST /api/v1/model-settings/{kind}/candidate/validate` | Check the edit with one real request and put it to use when it passes; an embedding model of another vector space waits for a reindex |
| Model settings | `GET /api/v1/model-settings/vector-index` | The vector index in use, whether it fits the embedding model, and the latest reindex |
| Model settings | `POST /api/v1/model-settings/vector-index/reindex` | Start a rebuild of the vector index for the embedding model |

Memory, Review and Entity routes belong to the Memory module of Apive Cloud;
an open-source server does not serve them.

A refused source configuration answers 400 with `detail`
`{"code": "config_invalid", "message", "fields": [{"key", "message"}]}`, where
`key` names the field at fault, or is `null` when no single field is.

The API schema is also available from FastAPI's generated OpenAPI endpoint while
the service is running.
