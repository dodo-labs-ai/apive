"""A device run of a document Source: the type's own Gene on the device, interpreted on the server (ADR 0058).

The device makes the provider calls a server run makes and hands the server
its manifest, its acquired inputs and its answers through the acquisition
routes. The server answers the manifest with what its run will ask beyond
discovery, by the server run's own rules, processes the attempt once it is
ready, and runs the sync with the type's recorded Gene. A device run and a
server run against the same provider end alike.
"""
from __future__ import annotations
import asyncio
import base64
import json
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
import pytest
from PIL import Image
from apive.genes.notion_gene import NotionGene
from apive.genes.toolkit.pdf import PdfMaterial
from apive.local_agent.acquisition_daemon import acquire_document_source
from apive.local_agent.document_acquisition import (
    ACQUIRED_BODY_REQUIRED,
    AcquiredBodyRequired,
    AcquiredInputPackage,
    AcquisitionAnswers,
    AcquisitionManifest,
    AcquisitionManifestTooLarge,
    AcquisitionRequests,
    body_sha256,
)
from apive.local_agent.device_manifest import DEVICE_MANIFEST_MAX_ITEMS
from apive.local_agent.source_contract import (
    DOCUMENT_ACQUISITION_OPERATION,
    LOCAL_AGENT_EXCLUDED_SCOPES_PAYLOAD_FIELD,
    LocalAgentLease,
)
from apive.models import (
    AbsenceAnswer,
    ContentItem,
    NormalizedContent,
    RawContent,
    ScopeListing,
    ScopeListingKind,
    SyncState,
)
from apive.pipeline.device_acquisition import document_acquisition_job_payload
from apive.source_artifacts import RawSourceArtifact, SourceArtifactDownload
from apive.source_item_failures import SourceItemFailure
from apive.source_projection import ProjectionScopeTransition
from apive.source_projection_config import canonical_projection_scope, projection_scope_fingerprint
from apive.storage.adapters.context import LOCAL_DEV_USER_ID
from apive.storage.database import Database
from apive.storage.document_store import LocalDocumentStore
from tests.device_report_fixture import (
    DEVICE_ID,
)
from tests.gene_fixture import (
    FakeGene,
)
from tests.source_type_fixture import (
    register_test_source_type,
)
from tests.generation_model_fixture import (
    assume_generation_model,
)
SOURCE_ID = "src-wiki"
WORKSPACE = "local"
PAGE_ROOT = "1f3c2a4b5d6e4f708a9b0c1d2e3f4a5b"
CONFIG = {"token": "wiki-token-secret", "root_pages": [PAGE_ROOT]}
FIRST_RUN = datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)
@pytest.fixture(autouse=True)
def _generation_model(monkeypatch):
    """The syncs of these tests start as they would with a generation model set up."""
    assume_generation_model(monkeypatch)


@dataclass
class Page:
    title: str
    body: str
    edited_at: datetime


class Wiki:
    """The provider: its pages, the ones in the configured tree, their attachments, and what it refuses to read."""

    def __init__(self) -> None:
        self.pages: dict[str, Page] = {}
        self.in_tree: set[str] = set()
        self.refused: set[str] = set()
        self.attachments: dict[str, bytes] = {}
        self.unreadable_attachments: set[str] = set()
        self.calls: list[str] = []

    def write(self, page_id: str, body: str, edited_at: datetime) -> None:
        self.pages[page_id] = Page(title=f"Page {page_id}", body=body, edited_at=edited_at)
        self.in_tree.add(page_id)

    def item(self, page_id: str) -> ContentItem:
        page = self.pages[page_id]
        return ContentItem(
            item_id=f"wiki-{page_id}",
            title=page.title,
            source_url=f"https://wiki.example.com/{page_id}",
            last_modified=page.edited_at,
            content_type="text/markdown",
            space_or_project="team_alpha",
            version=page.edited_at.isoformat(),
            extra={"page_id": page_id},
        )


class WikiUnavailable(RuntimeError):
    """The wiki could not serve a page this time."""

    retryable = True


class AttachmentUnreadable(RuntimeError):
    """The wiki could not serve an attachment; the error says nothing of whether it may pass."""


def _png() -> bytes:
    output = BytesIO()
    Image.new("RGB", (1, 1), color=(20, 40, 60)).save(output, format="PNG")
    return output.getvalue()


class WikiGene(FakeGene):
    """The type's Gene: acquisition reads ``provider``; interpretation is its own."""

    provider: Wiki | None = None
    listing_kinds = frozenset({ScopeListingKind.QUERY})

    @classmethod
    def metadata(cls):
        return replace(NotionGene.metadata(), name="wiki", display_name="Wiki")

    @classmethod
    def config_schema(cls):
        return NotionGene.config_schema()

    @classmethod
    def lists_scope(cls, config) -> bool:
        return True

    @classmethod
    def rediscovers_documents(cls, config: Mapping[str, object]) -> bool:
        return bool(config.get("rediscovers", True))

    def _wiki(self, call: str) -> Wiki:
        assert self.provider is not None, "the provider is reached only where acquisition runs"
        self.provider.calls.append(call)
        return self.provider

    async def discover(self, since=None):
        wiki = self._wiki("discover")
        for page_id in sorted(wiki.in_tree):
            if since is None or wiki.pages[page_id].edited_at >= since:
                yield wiki.item(page_id)

    async def list_scope(self):
        wiki = self._wiki("list_scope")
        return ScopeListing(kind=ScopeListingKind.QUERY, doc_ids=frozenset(f"wiki-{page_id}" for page_id in wiki.in_tree))

    async def confirm_absent(self, items):
        wiki = self._wiki("confirm_absent")
        return {
            item.item_id: AbsenceAnswer.EXISTS if item.extra["page_id"] in wiki.pages else AbsenceAnswer.ABSENT
            for item in items
        }

    async def rediscover(self, item):
        wiki = self._wiki("rediscover")
        page_id = str(item.extra["page_id"])
        if page_id in wiki.refused:
            raise WikiUnavailable(f"the wiki could not look up page {page_id}")
        return wiki.item(page_id) if page_id in wiki.in_tree else None

    async def fetch(self, item):
        wiki = self._wiki("fetch")
        page_id = str(item.extra["page_id"])
        if page_id in wiki.refused:
            raise WikiUnavailable(f"the wiki could not serve page {page_id}")
        # What fetch read is noted on the item, as a Gene that hydrates during fetch does.
        item.extra["read_from"] = "wiki"
        artifacts: tuple[RawSourceArtifact, ...] = ()
        if page_id in wiki.attachments:
            artifacts = (
                RawSourceArtifact(
                    provider_key=f"attachment-{page_id}",
                    parent_observation_type="document",
                    parent_provider_key=item.item_id,
                    provider_revision=wiki.pages[page_id].edited_at.isoformat(),
                    filename="diagram.png",
                    media_type="image/png",
                    declared_size_bytes=len(wiki.attachments[page_id]),
                    locator={"page_id": page_id},
                ),
            )
        return RawContent(
            item=item, body=wiki.pages[page_id].body.encode(), content_type="text/markdown", artifacts=artifacts
        )

    @asynccontextmanager
    async def open_source_artifact(self, artifact):
        wiki = self._wiki("open_source_artifact")
        page_id = str(artifact.locator["page_id"])
        if page_id in wiki.unreadable_attachments:
            raise AttachmentUnreadable(f"the wiki could not serve the attachment of page {page_id}")
        body = wiki.attachments[page_id]

        async def chunks():
            yield body

        yield SourceArtifactDownload(chunks=chunks(), media_type=artifact.media_type, content_length=len(body))

    async def normalize(self, raw):
        return NormalizedContent(item=raw.item, markdown_body=f"# {raw.item.title}\n\n{raw.body.decode()}")


class _Lease:
    """The leased ``document_acquisition`` job attempt, as the job broker validates it for each request."""

    def __init__(self) -> None:
        self.current = True
        self.held: LocalAgentLease | None = None

    @property
    def payload(self) -> Mapping[str, object]:
        assert self.held is not None
        return self.held.payload

    def lease(self, payload: Mapping[str, object], *, leased_at: datetime, acquisition_contract: int = 1) -> None:
        self.held = LocalAgentLease(
            payload=dict(payload),
            leased_at=leased_at,
            device_id=DEVICE_ID,
            acquisition_contract=acquisition_contract,
        )

    async def __call__(self, *args, **kwargs) -> LocalAgentLease | None:
        return self.held if self.current else None


class _RouteTransport:
    """The daemon's transport, over the server's acquisition routes."""

    def __init__(self, client, *, job: str, attempt: int = 1) -> None:
        self._client = client
        self._attempt = {"local_agent_job_id": job, "local_agent_attempt_count": attempt}
        self.manifest_sha256 = ""
        self.manifest_status: int | None = None
        self.bodies_uploaded = 0

    def _post(self, path: str, body: dict) -> dict:
        response = self._client.post(f"/api/v1/sources/{SOURCE_ID}/acquisition/{path}", json={**self._attempt, **body})
        assert response.status_code == 200, response.text
        return response.json()

    async def submit_manifest(self, manifest: AcquisitionManifest) -> AcquisitionRequests:
        answer = await asyncio.to_thread(self._post, "manifest", {"manifest": manifest.to_payload()})
        self.manifest_sha256 = answer["manifest_sha256"]
        return AcquisitionRequests.from_payload(answer["requests"])

    def _upload_artifact(self, item, artifact, body) -> str:
        response = self._client.post(
            f"/api/v1/sources/{SOURCE_ID}/adapter/artifacts",
            params={
                "source_unit_key": item.item_id,
                "provider_key": artifact.provider_key,
                "provider_revision": artifact.provider_revision,
                "parent_observation_type": artifact.parent_observation_type,
                "parent_provider_key": artifact.parent_provider_key,
                "filename": artifact.filename,
                "media_type": artifact.media_type,
                **self._attempt,
            },
            content=body,
            headers={"content-type": artifact.media_type},
        )
        assert response.status_code == 200, response.text
        return str(response.json()["input_sha256"])

    async def upload_artifact(self, item, artifact, body) -> str:
        return await asyncio.to_thread(self._upload_artifact, item, artifact, body)

    async def held_bodies(self, body_sha256s) -> list[str]:
        answer = await asyncio.to_thread(self._post, "held-bodies", {"body_sha256s": list(body_sha256s)})
        return answer["held"]

    def _upload_input(self, package: AcquiredInputPackage, body: bytes | None) -> None:
        response = self._client.post(
            f"/api/v1/sources/{SOURCE_ID}/acquisition/inputs",
            json={
                **self._attempt,
                "package": package.to_payload(),
                "body": base64.b64encode(body).decode("ascii") if body is not None else None,
            },
        )
        if response.status_code == 409 and response.json()["detail"] == ACQUIRED_BODY_REQUIRED:
            raise AcquiredBodyRequired(package.body_sha256)
        assert response.status_code == 200, response.text
        self.bodies_uploaded += body is not None

    async def upload_input(self, package: AcquiredInputPackage, body: bytes | None) -> None:
        await asyncio.to_thread(self._upload_input, package, body)

    async def stored_extras(self, item_ids) -> dict:
        answer = await asyncio.to_thread(self._post, "stored-extras", {"item_ids": list(item_ids)})
        return answer["stored_extras"]

    async def submit_answers(self, answers: AcquisitionAnswers) -> None:
        await asyncio.to_thread(
            self._post, "answers", {"manifest_sha256": self.manifest_sha256, "answers": answers.to_payload()}
        )


async def _no_pause(_delay: float) -> None:
    return None


def _package(item: ContentItem, body: bytes, **acquired) -> AcquiredInputPackage:
    return AcquiredInputPackage(item=item, body_sha256=body_sha256(body), content_type="text/markdown", **acquired)


def _base64(body: bytes) -> str:
    return base64.b64encode(body).decode("ascii")


def _connect(path, *, executor: str = "server") -> Database:
    """A deployment's database holding the wiki Source, run by ``executor``; a device one runs on ``DEVICE_ID``."""

    database = Database(str(path))
    asyncio.run(database.connect())
    asyncio.run(
        database.upsert_source(
            id=SOURCE_ID,
            type="wiki",
            name="Team wiki",
            config_json=json.dumps(CONFIG),
            created_by_user_id=LOCAL_DEV_USER_ID,
            access_policy="workspace",
            owner_user_id=LOCAL_DEV_USER_ID,
            executor=executor,
            execution_device_id=DEVICE_ID if executor == "device" else None,
        )
    )
    return database


@pytest.fixture
def wiki(monkeypatch) -> Wiki:
    provider = Wiki()
    register_test_source_type(monkeypatch, "wiki", WikiGene, unit_noun="page", scope_fields=("root_pages",))
    monkeypatch.setattr(WikiGene, "provider", provider)
    return provider


WIKI_TOKEN = "wiki-device-token"
DAEMON_SERVER = "http://127.0.0.1:8765"
@pytest.fixture
def held_wiki_token(monkeypatch) -> list[object]:
    """This device holds the wiki Source's token in its keyring; returns the tokens each device Gene was opened with."""

    import sys

    from apive.local_agent.device_credentials import device_credentials
    from tests.test_daemon_service import FakeKeyring

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring())
    device_credentials(DAEMON_SERVER).set(SOURCE_ID, {"token": WIKI_TOKEN}, site=None)
    tokens: list[object] = []
    opened = WikiGene.__init__

    def init(self, config, source_id, *args, **kwargs):
        tokens.append(config.get("token"))
        opened(self, config, source_id, *args, **kwargs)

    monkeypatch.setattr(WikiGene, "__init__", init)
    return tokens


def _fail(database: Database, doc_id: str, item: ContentItem | None) -> None:
    failed_at = datetime(2026, 11, 23, tzinfo=timezone.utc)
    asyncio.run(
        database.upsert_source_item_failure(
            SourceItemFailure(
                source_id=SOURCE_ID,
                document_id=doc_id,
                stage="fetch",
                error_class="builtins.RuntimeError",
                message="the wiki refused it",
                retryable=True,
                release="test",
                failures_in_release=1,
                first_failed_at=failed_at,
                last_failed_at=failed_at,
                item=item,
            )
        )
    )


def _manifest_route(client, manifest: AcquisitionManifest, *, job: str = "job-1"):
    return client.post(
        f"/api/v1/sources/{SOURCE_ID}/acquisition/manifest",
        json={"local_agent_job_id": job, "local_agent_attempt_count": 1, "manifest": manifest.to_payload()},
    )


def test_the_device_fails_a_listing_above_the_bound_before_it_fetches_anything(wiki):
    for page_id in range(DEVICE_MANIFEST_MAX_ITEMS + 1):
        wiki.write(str(page_id), "body", FIRST_RUN)

    class Untouched:
        async def submit_manifest(self, manifest):
            raise AssertionError("nothing is submitted")

        async def held_bodies(self, body_sha256s):
            return ()

        async def upload_input(self, package, body):
            raise AssertionError("nothing is uploaded")

        async def stored_extras(self, item_ids):
            raise AssertionError("nothing is fetched")

    with pytest.raises(AcquisitionManifestTooLarge) as raised:
        asyncio.run(
            acquire_document_source(
                {"config": dict(CONFIG), "since": FIRST_RUN.isoformat()},
                open_gene=lambda config: WikiGene(dict(config), SOURCE_ID),
                transport=Untouched(),  # type: ignore[arg-type]
                exports_pdf=False,
            )
        )

    assert f"holds {DEVICE_MANIFEST_MAX_ITEMS + 1} items" in str(raised.value)
    assert "fetch" not in wiki.calls


def test_the_device_makes_the_server_runs_calls_in_order_with_one_gene_and_reports_its_progress(wiki):
    for page_id in ("a", "b"):
        wiki.write(page_id, f"body of {page_id}", FIRST_RUN)
    opened: list[WikiGene] = []
    events: list[str] = []

    class Recording:
        async def submit_manifest(self, manifest):
            events.append(f"manifest:{[item.item_id for item in manifest.discovered]}")
            # The manifest names the items as discovery yielded them, not as fetch changed them.
            assert all("read_from" not in item.extra for item in manifest.discovered)
            return AcquisitionRequests(confirm=(wiki.item("a"),), rediscover=(wiki.item("b"),))

        async def held_bodies(self, body_sha256s):
            return ()

        async def upload_input(self, package, body):
            events.append(f"input:{package.item.item_id}")

        async def stored_extras(self, item_ids):
            return {}

        async def submit_answers(self, answers):
            events.append(f"answers:{sorted(answers.absence)}:{sorted(answers.rediscovered)}")

    def open_gene(config):
        gene = WikiGene(dict(config), SOURCE_ID)
        opened.append(gene)
        return gene

    reported: list[tuple[str, int, int | None]] = []
    summary = asyncio.run(
        acquire_document_source(
            {"config": dict(CONFIG), "since": None},
            open_gene=open_gene,
            transport=Recording(),  # type: ignore[arg-type]
            exports_pdf=False,
            report=lambda phase, completed, total: reported.append((phase, completed, total)),
        )
    )

    assert len(opened) == 1
    assert wiki.calls == ["discover", "list_scope", "fetch", "fetch", "confirm_absent", "rediscover", "fetch"]
    assert events == [
        "input:wiki-a",
        "input:wiki-b",
        "manifest:['wiki-a', 'wiki-b']",
        "input:wiki-b",
        "answers:['wiki-a']:['wiki-b']",
    ]
    assert (summary.discovered, summary.uploaded, summary.failed) == (2, 3, 0)
    # Discovery counts what it has found; reading counts on into what the manifest response adds.
    assert reported == [
        ("discovering", 0, None),
        ("discovering", 1, None),
        ("discovering", 2, None),
        ("fetching", 0, 2),
        ("fetching", 1, 2),
        ("fetching", 2, 2),
        ("fetching", 2, 3),
        ("fetching", 3, 3),
    ]


def test_a_lease_lost_while_discovering_stops_the_attempt_before_it_reads_or_submits(wiki):
    from apive.local_agent.runner import CloudJobLeaseLost

    for page_id in ("a", "b"):
        wiki.write(page_id, f"body of {page_id}", FIRST_RUN)

    class Untouched:
        def __getattr__(self, name):
            raise AssertionError(f"the attempt called {name} after its lease was lost")

    def report(phase, completed, total):
        # The heartbeat raises from its progress report once the server has leased the job again.
        if phase == "discovering" and completed == 1:
            raise CloudJobLeaseLost("job-0 was leased again")

    with pytest.raises(CloudJobLeaseLost):
        asyncio.run(
            acquire_document_source(
                {"config": dict(CONFIG), "since": None},
                open_gene=lambda config: WikiGene(dict(config), SOURCE_ID),
                transport=Untouched(),  # type: ignore[arg-type]
                exports_pdf=False,
                report=report,
            )
        )

    assert "fetch" not in wiki.calls


def test_the_job_carries_the_configuration_without_secrets_since_and_the_due_excluded_scopes(tmp_path, wiki):
    database = _connect(tmp_path / "jobs.db")
    store = LocalDocumentStore(str(tmp_path / "docs"))
    previous = {**CONFIG, "root_pages": ["0a0b0c0d0e0f40718293a4b5c6d7e8f9"]}

    async def scenario():
        fresh = await document_acquisition_job_payload(database, store, await database.get_source(SOURCE_ID))
        await database.upsert_sync_state(SyncState(source=SOURCE_ID, last_sync_at=FIRST_RUN, last_sync_status="success"))
        reprocess = await document_acquisition_job_payload(
            database, store, await database.get_source(SOURCE_ID), reprocess_document_ids=("wiki-b", "wiki-a")
        )
        transition = ProjectionScopeTransition(
            id="t1",
            source_id=SOURCE_ID,
            previous_scope=canonical_projection_scope("wiki", previous),
            target_scope=canonical_projection_scope("wiki", CONFIG),
            created_at=FIRST_RUN.isoformat(),
        )
        await database.upsert_source(
            id=SOURCE_ID,
            type="wiki",
            name="Team wiki",
            config_json=json.dumps(CONFIG),
            access_policy="workspace",
            owner_user_id=LOCAL_DEV_USER_ID,
            projection_scope_transition=transition,
        )
        not_due = await document_acquisition_job_payload(database, store, await database.get_source(SOURCE_ID))
        await database.start_projection_scope_transition("t1", run_id="run-1")
        await database.fail_projection_scope_transition(
            "t1", run_id="run-1", error="excluded listings missing", excluded_scopes_due=True
        )
        due = await document_acquisition_job_payload(database, store, await database.get_source(SOURCE_ID))
        return fresh, reprocess, not_due, due

    try:
        fresh, reprocess, not_due, due = asyncio.run(scenario())
    finally:
        asyncio.run(database.close())

    assert fresh["operation"] == DOCUMENT_ACQUISITION_OPERATION
    assert fresh["config"] == {"root_pages": [PAGE_ROOT]}
    assert fresh["since"] is None
    assert (reprocess["reprocess"], reprocess["since"]) == (["wiki-a", "wiki-b"], None)
    # A transition run discovers everything; the excluded scopes wait for the run that reaches them.
    assert not_due["since"] is None and LOCAL_AGENT_EXCLUDED_SCOPES_PAYLOAD_FIELD not in not_due
    assert due[LOCAL_AGENT_EXCLUDED_SCOPES_PAYLOAD_FIELD] == [
        {
            "scope_key": projection_scope_fingerprint(canonical_projection_scope("wiki", previous)),
            "config": {"root_pages": ["0a0b0c0d0e0f40718293a4b5c6d7e8f9"]},
        }
    ]


def _own(database: Database) -> None:
    """Make the local user the Source's execution owner, whose laptop is its execution device."""

    asyncio.run(
        database.upsert_source(
            id=SOURCE_ID,
            type="wiki",
            name="Team wiki",
            config_json=json.dumps(CONFIG),
            access_policy="workspace",
            owner_user_id=LOCAL_DEV_USER_ID,
            execution_owner_user_id=LOCAL_DEV_USER_ID,
            executor="device",
            execution_device_id=DEVICE_ID,
        )
    )


def _process(client, *, job: str, attempt: int = 1):
    return client.post(
        f"/api/v1/sources/{SOURCE_ID}/process",
        json={"local_agent_job_id": job, "local_agent_attempt_count": attempt},
    )


def test_the_daemon_lists_each_excluded_scope_with_an_instance_of_its_own_after_the_fetches(wiki):
    wiki.write("a", "body of a", FIRST_RUN)
    opened: list[dict] = []
    events: list[str] = []

    class Recording:
        async def submit_manifest(self, manifest):
            events.append("manifest")
            events.extend(
                f"excluded:{listing.scope_key}:{sorted(listing.doc_ids)}" for listing in manifest.excluded_listings
            )
            return AcquisitionRequests()

        async def held_bodies(self, body_sha256s):
            return ()

        async def upload_input(self, package, body):
            events.append(f"input:{package.item.item_id}")

        async def stored_extras(self, item_ids):
            return {}

        async def submit_answers(self, answers):
            raise AssertionError("nothing was asked")

    def open_gene(config):
        opened.append(dict(config))
        return WikiGene(dict(config), SOURCE_ID)

    other_root = {"root_pages": ["0a0b0c0d0e0f40718293a4b5c6d7e8f9"]}
    asyncio.run(
        acquire_document_source(
            {
                "config": dict(CONFIG),
                "since": None,
                LOCAL_AGENT_EXCLUDED_SCOPES_PAYLOAD_FIELD: [{"scope_key": "scope-1", "config": other_root}],
            },
            open_gene=open_gene,
            transport=Recording(),  # type: ignore[arg-type]
            exports_pdf=False,
        )
    )

    assert opened == [dict(CONFIG), other_root]
    assert wiki.calls == ["discover", "list_scope", "fetch", "list_scope"]
    assert events == ["input:wiki-a", "manifest", "excluded:scope-1:['wiki-a']"]


def _routed_client(client):
    """A daemon API client whose requests reach the device deployment's routes."""

    from urllib.parse import urlsplit

    from apive.api_target import build_target
    from apive.tool_client import ToolClient

    tool_client = ToolClient(target=build_target(origin=DAEMON_SERVER, edition="oss"), api_token=None)

    def http_json(method: str, url: str, body: dict | None) -> dict:
        response = client.request(method, urlsplit(url).path, json=body)
        if response.status_code >= 400:
            detail = response.json().get("detail")
            return {"error": "Apive API request failed", "status_code": response.status_code, "detail": detail}
        return response.json() if response.content else {}

    def push_source_artifact(*, source_id: str, content: bytes, **params) -> dict:
        response = client.post(
            f"/api/v1/sources/{source_id}/adapter/artifacts",
            params=params,
            content=content,
            headers={"Content-Type": params["media_type"]},
        )
        if response.status_code >= 400:
            return {"error": "Apive API request failed", "status_code": response.status_code}
        return response.json()

    tool_client._http_json = http_json  # type: ignore[method-assign]
    tool_client.push_source_artifact = push_source_artifact  # type: ignore[method-assign]
    return tool_client


def _answering(tool_client, route: str, answers: list[dict], *, delivered: bool = False) -> list[str]:
    """Answer the daemon API client's first calls to ``route`` with ``answers``, in order; return every call sent to it.

    A ``delivered`` call reaches the server first, and only its answer is lost.
    """

    from urllib.parse import urlsplit

    reach_server = tool_client._http_json
    sent: list[str] = []

    def http_json(method: str, url: str, body: dict | None) -> dict:
        if urlsplit(url).path.endswith(route):
            sent.append(url)
            if len(sent) <= len(answers):
                if delivered:
                    reach_server(method, url, body)
                return answers[len(sent) - 1]
        return reach_server(method, url, body)

    tool_client._http_json = http_json  # type: ignore[method-assign]
    return sent


# What the daemon API client returns for a gateway's 502 page, which is not JSON.
BAD_GATEWAY = {"error": "Apive API request failed", "status_code": 502, "code": None, "detail": "502 Bad Gateway"}
@pytest.fixture
def pauses(monkeypatch) -> list[float]:
    """The pauses the daemon's acquisition transport takes before sending a call again, taken at once."""

    import functools

    import apive.main as main

    taken: list[float] = []

    async def pause(seconds: float) -> None:
        taken.append(seconds)

    monkeypatch.setattr(
        main, "_ClientAcquisitionTransport", functools.partial(main._ClientAcquisitionTransport, sleep=pause)
    )
    return taken


def _leased_job(device, lease, wiki) -> dict:
    wiki.write("a", "body of a", FIRST_RUN - timedelta(hours=1))
    source = asyncio.run(device.db.get_source(SOURCE_ID))
    payload = asyncio.run(document_acquisition_job_payload(device.db, device.doc_store, source))
    lease.lease(payload, leased_at=FIRST_RUN)
    return {"job_id": "job-0", "attempt_count": 1, "operation": DOCUMENT_ACQUISITION_OPERATION, "payload": payload}


def test_an_artifact_upload_the_server_answers_while_briefly_unavailable_is_sent_again():
    import apive.main as main
    from apive.api_target import build_target
    from apive.tool_client import ToolClient

    answers = [BAD_GATEWAY, {"input_sha256": "f" * 64}]
    sent: list[dict] = []
    paused: list[float] = []

    class Uploading(ToolClient):
        def push_source_artifact(self, **arguments) -> dict:
            sent.append(arguments)
            return answers[len(sent) - 1]

    async def pause(seconds: float) -> None:
        paused.append(seconds)

    transport = main._ClientAcquisitionTransport(
        Uploading(target=build_target(origin=DAEMON_SERVER, edition="oss"), api_token=None),
        source_id=SOURCE_ID,
        job_id="job-0",
        attempt_count=1,
        sleep=pause,
    )
    artifact = RawSourceArtifact(
        provider_key="attachment-a",
        parent_observation_type="document",
        parent_provider_key="wiki-a",
        provider_revision="1",
        filename="diagram.png",
        media_type="image/png",
    )
    item = ContentItem(item_id="wiki-a", title="Page a", source_url="https://wiki.example.com/a", last_modified=FIRST_RUN)

    input_sha256 = asyncio.run(transport.upload_artifact(item, artifact, b"png"))

    assert input_sha256 == "f" * 64
    assert [arguments["provider_key"] for arguments in sent] == ["attachment-a", "attachment-a"]
    assert sent[0] == sent[1]
    assert paused == [2]


def test_a_daemon_job_above_the_bound_fails_with_the_count_and_is_not_retried(wiki, tmp_path, held_wiki_token):
    import apive.main as main
    from apive.api_target import build_target
    from apive.local_agent.runner import LocalAgentRunner
    from apive.local_agent.state import LocalAgentStateStore
    from apive.tool_client import ToolClient

    count = DEVICE_MANIFEST_MAX_ITEMS + 1
    for page_id in range(count):
        wiki.write(str(page_id), "body", FIRST_RUN)
    client = ToolClient(target=build_target(origin=DAEMON_SERVER, edition="oss"), api_token=None)
    completed: list[tuple] = []
    runner = LocalAgentRunner(
        state_store=LocalAgentStateStore(tmp_path / "state.json"),
        cloud_job_handler=lambda job: main._run_cloud_local_agent_job(job, client),
        cloud_jobs_provider=lambda: {
            "jobs": [
                {
                    "job_id": "job-large",
                    "operation": DOCUMENT_ACQUISITION_OPERATION,
                    "source_id": SOURCE_ID,
                    "attempt_count": 1,
                    "payload": {"source_type": "wiki", "config": {"root_pages": [PAGE_ROOT]}, "since": None},
                }
            ]
        },
        cloud_job_completer=lambda job_id, attempt_count, status, result, error=None: (
            completed.append((job_id, status, result, error)) or {"ok": True}
        ),
    )

    runner.run_once(now=FIRST_RUN)

    [(job_id, status, result, error)] = completed
    assert (job_id, status) == ("job-large", "failed")
    assert result["retryable"] is False
    assert f"holds {count} items" in result["error"]
    assert str(count) in (error or "")
    assert "fetch" not in wiki.calls


@pytest.fixture
def exporting_wiki(monkeypatch, wiki) -> list[str]:
    """The wiki type exports a PDF of each page, which a stored input must hold; returns the titles rendered.

    The export material is the page's HTML. Rendering is the server's: it
    reads only the material.
    """

    from apive import source_types

    rendered: list[str] = []

    async def fetch_pdf_material(self, item):
        wiki = self._wiki("fetch_pdf_material")
        page_id = str(item.extra["page_id"])
        if page_id in wiki.refused_exports:
            raise WikiUnavailable(f"the wiki could not export page {page_id}")
        return PdfMaterial(title=item.title, html=f"<p>{wiki.pages[page_id].body}</p>")

    async def render_pdf(self, material):
        rendered.append(material.title)
        return b"%PDF-1.4\n" + material.html.encode() + b"\n" + b"x" * 128 + b"\n%%EOF"

    def requires_pdf_artifact(self, *, item, stored_input, existing_hash, new_hash):
        return stored_input is None or existing_hash != new_hash or not stored_input.pdf_content_uri

    wiki.refused_exports = set()
    monkeypatch.setattr(WikiGene, "fetch_pdf_material", fetch_pdf_material, raising=False)
    monkeypatch.setattr(WikiGene, "render_pdf", render_pdf, raising=False)
    monkeypatch.setattr(WikiGene, "requires_pdf_artifact", requires_pdf_artifact, raising=False)
    monkeypatch.delitem(source_types._DESCRIPTORS, "wiki")
    register_test_source_type(
        monkeypatch, "wiki", WikiGene, unit_noun="page", scope_fields=("root_pages",), exports_pdf=True
    )
    return rendered


