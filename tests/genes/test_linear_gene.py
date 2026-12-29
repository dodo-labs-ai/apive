"""Discovery, absence evidence and hydration through the Linear transport fake."""

import json
from contextlib import aclosing

import httpx
import pytest

from apive.genes import linear_api
from apive.genes.linear_api import LinearQueryError
from apive.models import AbsenceAnswer, ScopeListingKind
from tests.contracts.document_fakes import CHANGED_SINCE, ProviderListing
from tests.contracts.document_fakes.linear import (
    FAKES,
    FILTERED,
    TEAM,
    UPLOAD,
    LinearFakes,
    _Provider,
    connected,
    page,
    stored,
    uuid,
)
from tests.support.connector_http_fixture import FakeConnectorHttp


def ids(*numbers):
    return {stored(n).item_id for n in numbers}


@pytest.mark.parametrize(
    "config,full,delta",
    [
        (TEAM, ids(1, 2, 3, 4, 8), ids(1, 2, 3, 4)),
        (FILTERED, ids(1, 3, 5, 8), ids(1, 3, 5)),
        ({**TEAM, "include_comments": "false"}, ids(1, 2, 3, 4, 8), ids(1, 2)),
    ],
)
async def test_listing_discovery_and_rediscovery_agree(config, full, delta):
    assert isinstance(FAKES, LinearFakes)
    async with FAKES.connect(config) as conn:
        gene = conn.gene
        assert gene.lists_scope(config) and gene.rediscovers_documents(config)
        since = CHANGED_SINCE.replace(microsecond=900000)
        changed = [i.item_id async for i in gene.discover(since)]
        assert len(changed) == len(delta) and set(changed) == delta
        assert ("POST /graphql Comments" in conn.requests) == (config.get("include_comments") != "false")
        listing = await gene.list_scope()
        assert listing.kind is ScopeListingKind.QUERY and listing.doc_ids == full
        items = [item async for item in gene.discover(None)]
        assert {item.item_id for item in items} == full
        before = len(conn.requests)
        assert await gene.list_scope() == listing
        assert len(conn.requests) == before
        matches = [await gene.rediscover(item) for item in FAKES.rediscover_candidates(config)]
        assert [item for item in matches if item] == items
        if config.get("include_comments") == "false":
            envelope = json.loads((await gene.fetch(items[0])).body)
            assert not envelope["comments_included"] and envelope["comments"] == []
    assert len(conn.clients) == 2 and all(client.is_closed for client in conn.clients)


@pytest.mark.parametrize(
    "listing,error", [(ProviderListing.TRUNCATED, RuntimeError), (ProviderListing.FAILED, httpx.HTTPStatusError)]
)
async def test_incomplete_listing_never_proves_absence(listing, error):
    async with FAKES.connect(TEAM, listing) as conn:
        with pytest.raises(error):
            await conn.gene.list_scope()
        with pytest.raises(error):
            _ = [item async for item in conn.gene.discover()]
        assert conn.gene._discovered_scope is None


@pytest.mark.parametrize(
    "status,answer",
    [
        (200, AbsenceAnswer.EXISTS),
        (403, AbsenceAnswer.HIDDEN),
        (404, AbsenceAnswer.ABSENT),
        (410, AbsenceAnswer.ABSENT),
    ],
)
async def test_individual_probe_for_omitted_issue(status, answer):
    async with FAKES.reading_by_id(status) as (conn, items):
        assert await conn.gene.confirm_absent(items) == {items[0].item_id: answer}


@pytest.mark.parametrize("status", [429, 500, 503, 401])
async def test_failed_confirmation_raises_and_retries_when_appropriate(status):
    async with FAKES.reading_by_id(status) as (conn, items):
        with pytest.raises(httpx.HTTPStatusError):
            await conn.gene.confirm_absent(items)
        if status in FAKES.retry_waits:
            low, high = FAKES.retry_waits[status]
            assert any(low <= wait <= high for wait in conn.waits)
            assert conn.requests.count("POST /graphql Issue") == 4


async def test_batch_preserves_archived_and_moved_issues_and_probes_omissions():
    async with FAKES.connect(TEAM) as conn:
        answers = await conn.gene.confirm_absent([stored(n) for n in range(1, 102)])
        assert len(answers) == 101
        assert answers[stored(5).item_id] == answers[stored(6).item_id] == AbsenceAnswer.EXISTS
        assert answers[stored(7).item_id] == answers[stored(9).item_id] == AbsenceAnswer.ABSENT
        assert conn.requests.count("POST /graphql CheckIssues") == 2
        assert conn.requests.count("POST /graphql Issue") == 93


_NOT_FOUND = {"path": ["issue"], "extensions": {"code": "NOT_FOUND"}}
_MISSING_ISSUE = {
    "message": "Entity not found: Issue",
    "path": ["issue"],
    "extensions": {
        "code": "INPUT_ERROR",
        "type": "invalid input",
        "statusCode": 400,
        "userError": True,
        "userPresentableMessage": "Could not find referenced Issue.",
    },
}


async def test_issue_lookup_recognizes_linear_not_found_input_error():
    await _probe(None, [_MISSING_ISSUE], AbsenceAnswer.ABSENT)


@pytest.mark.parametrize(
    "change",
    [
        {"code": "BAD_USER_INPUT"},
        {"type": "forbidden"},
        {"statusCode": 403},
        {"userError": False},
    ],
)
async def test_contradictory_extensions_do_not_prove_issue_absence(change):
    error = {**_MISSING_ISSUE, "extensions": {**_MISSING_ISSUE["extensions"], **change}}
    await _probe(None, [error], None)


@pytest.mark.parametrize("status", [400, 404, 410])
async def test_http_failure_cannot_confirm_missing_issue_from_input_error(status):
    await _probe(None, [_MISSING_ISSUE], None, status=status)


@pytest.mark.parametrize("data", [None, {"issue": None}])
@pytest.mark.parametrize(
    "extensions,answer",
    [
        ({"type": "EntityNotFoundError"}, AbsenceAnswer.ABSENT),
        ({"code": "ENTITY_NOT_FOUND"}, AbsenceAnswer.ABSENT),
        ({"code": "NOT_FOUND"}, AbsenceAnswer.ABSENT),
        ({"code": "FORBIDDEN"}, AbsenceAnswer.HIDDEN),
    ],
)
async def test_typed_issue_error_settles_absence(data, extensions, answer):
    await _probe(data, [{"path": ["issue"], "extensions": extensions}], answer)


@pytest.mark.parametrize(
    "data,errors",
    [
        ({"issue": None}, [{"message": "Entity not found"}]),
        ({"issue": None}, [_NOT_FOUND, {"message": "timeout"}]),
        ({"issue": {"id": uuid(9)}}, [_NOT_FOUND]),
        (None, [{"extensions": {"code": "NOT_FOUND"}}]),
        (None, [{**_MISSING_ISSUE, "message": "Entity not found: Project"}]),
        (None, [{**_MISSING_ISSUE, "message": "Invalid issue ID"}]),
        (None, [{**_MISSING_ISSUE, "type": "AuthenticationError"}]),
        (None, [{**_MISSING_ISSUE, "path": ["issue", "team"]}]),
        (None, [_MISSING_ISSUE, {"message": "timeout"}]),
        ({"issue": None}, [_MISSING_ISSUE]),
        ({"issue": {"id": uuid(9)}}, [_MISSING_ISSUE]),
        (None, [{**_NOT_FOUND, "type": "AuthenticationError"}]),
        (None, [{**_NOT_FOUND, "path": ["issue", "id"]}]),
        ({}, [_NOT_FOUND]),
        ({"issue": None}, [{**_NOT_FOUND, "path": ["viewer"]}]),
    ],
)
async def test_ambiguous_issue_errors_do_not_settle_absence(data, errors):
    await _probe(data, errors, None)


async def _probe(data, errors, answer, *, status=200):
    provider = _Provider()

    def handle(request):
        if "query Issue(" in json.loads(request.content)["query"]:
            return httpx.Response(status, json={"data": data, "errors": errors})
        return provider.handle(request)

    provider.http = FakeConnectorHttp(handle)
    async with connected(provider) as conn:
        if answer:
            assert await conn.gene.confirm_absent([stored(9)]) == {stored(9).item_id: answer}
        else:
            with pytest.raises(LinearQueryError):
                await conn.gene.confirm_absent([stored(9)])


@pytest.mark.parametrize("finish", [True, False])
async def test_trash_during_or_after_full_discovery_is_removed_from_listing(finish):
    provider = _Provider()
    async with connected(provider) as conn, aclosing(conn.gene.discover()) as walk:
        item = await anext(walk)
        if finish:
            _ = [i async for i in walk]
        provider.issues[uuid(1)]["trashed"] = True
        with pytest.raises(RuntimeError, match="trash"):
            await conn.gene.fetch(item)
        if not finish:
            _ = [i async for i in walk]
        assert item.item_id not in (await conn.gene.list_scope()).doc_ids
        provider.issues[uuid(1)]["trashed"] = False
        await conn.gene.fetch(item)
        assert item.item_id in (await conn.gene.list_scope()).doc_ids


@pytest.mark.parametrize(
    "changes",
    [
        {"project": None},
        {"project": {"name": "Other"}},
        {"labels": page([{"name": "Other"}])},
        {"labels": page([{"name": "Other"}, {"name": "latency"}], size=1)},
    ],
)
async def test_hydration_checks_current_project_and_labels(monkeypatch, changes):
    monkeypatch.setattr(linear_api, "_MAX_NESTED_PAGES", 1)
    provider = _Provider()
    async with connected(provider, FILTERED) as conn:
        items = [item async for item in conn.gene.discover()]
        item = next(item for item in items if item.item_id == stored(1).item_id)
        provider.issues[uuid(1)].update(changes)
        with pytest.raises(RuntimeError, match="projects|labels"):
            await conn.gene.fetch(item)
        assert not any(request.startswith("HEAD") for request in conn.requests)


@pytest.mark.parametrize("team", ["ENG", "OPS"])
async def test_parent_titles_are_redacted_before_storage(team):
    provider = _Provider()
    parent = {"team": {"key": team}, "identifier": f"{team}-91", "title": "Restricted", "id": uuid(91)}
    provider.issues[uuid(1)]["parent"] = parent
    async with connected(provider) as conn:
        raw = await conn.gene.fetch(stored(1))
        assert json.loads(raw.body)["issue"]["parent"] == (parent if team == "ENG" else {"identifier": "OPS-91"})
        assert (b"Restricted" in raw.body) is (team == "ENG")


@pytest.mark.parametrize("limited", [False, True])
async def test_all_nested_pages_and_first_upload_owner(monkeypatch, limited):
    if limited:
        monkeypatch.setattr(linear_api, "_MAX_NESTED_PAGES", 1)
    provider = _Provider()
    issue = provider.issues[uuid(1)]
    issue["description"] = "Overview"
    original = issue["comments"]["nodes"][0]
    rows = {
        "comments": [
            {
                **original,
                "id": uuid(30 + i),
                "createdAt": f"2026-01-0{i}T00:00:00Z",
                "body": f"![graph](https://uploads.linear.app/{UPLOAD}?signature={i})",
            }
            for i in (3, 1, 2)
        ],
        "labels": [{"name": label} for label in ["A", "B", "C"]],
        "attachments": [{"title": "Review", "url": f"https://example.com/{n}"} for n in range(3)],
    }
    issue.update({name: page(nodes) for name, nodes in rows.items()})

    def handle(request):
        if request.method == "POST":
            body = json.loads(request.content)
            if "query Issue(" in body["query"] and body["variables"].get("after"):
                (name,) = [name for name in rows if f"{name}(" in body["query"]]
                assert "after: $after" in body["query"]
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "issue": {
                                "id": uuid(1),
                                "trashed": False,
                                name: page(rows[name], body["variables"]["after"]),
                            }
                        }
                    },
                )
        return provider.handle(request)

    provider.http = FakeConnectorHttp(handle)
    async with connected(provider) as conn:
        raw = await conn.gene.fetch(stored(1))
        envelope = json.loads(raw.body)
        assert envelope["truncated"] is limited
        count = 2 if limited else 3
        assert len(envelope["comments"]) == count
        assert len(envelope["issue"]["labels"]) == len(envelope["issue"]["attachments"]) == count
        assert envelope["comments"][0]["id"] == uuid(31)
        (artifact,) = raw.artifacts
        assert (artifact.provider_key, artifact.parent_observation_type, artifact.parent_provider_key) == (
            UPLOAD,
            "comment",
            uuid(31),
        )
        assert conn.requests.count(f"HEAD /{UPLOAD}") == 1


async def test_both_delta_queries_include_the_cursor_second():
    provider = _Provider()
    provider.issues[uuid(1)]["updatedAt"] = CHANGED_SINCE.isoformat()
    provider.issues[uuid(3)]["comments"]["nodes"][0]["updatedAt"] = CHANGED_SINCE.isoformat()
    async with connected(provider) as conn:
        since = CHANGED_SINCE.replace(microsecond=999999)
        changed = {i.item_id async for i in conn.gene.discover(since)}
        assert changed == ids(1, 2, 3, 4)


async def test_a_team_move_changes_the_address_but_preserves_document_identity():
    provider = _Provider()
    async with connected(provider, {**TEAM, "team_keys": ["ENG", "OPS"]}) as conn:
        original = await conn.gene.rediscover(stored(1))
        provider.issues[uuid(1)].update(
            team={"key": "OPS", "id": uuid(11)}, identifier="OPS-12", url="https://linear.app/acme/issue/OPS-12"
        )
        moved = await conn.gene.rediscover(original)
        assert moved.item_id == original.item_id and moved.source_url != original.source_url
        assert moved.extra["identifier"] == "OPS-12" and moved.space_or_project == "OPS"
