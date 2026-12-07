"""A daemon's setup and sync lanes (ADR 0059): the store, the route, the runner and the order of lease answers."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import apive.server.admin_api as admin_api
from apive.local_agent import device_credentials
from apive.local_agent.credential_check import CREDENTIAL_CHECK_OPERATION, SiteTokenChecks
from apive.local_agent.device_lease import DeviceLeaseAnswers
from apive.local_agent.device_report import declared_acquisition_contracts
from apive.local_agent.runner import LocalAgentRunner
from apive.local_agent.sealed_entry import CREDENTIAL_KEY_OPERATION, CREDENTIAL_STORE_OPERATION
from apive.local_agent.source_contract import (
    LOCAL_AGENT_SETUP_LANE,
    LOCAL_AGENT_SYNC_LANE,
    LOCAL_AGENT_SYNC_OPERATIONS,
    local_agent_lane,
)
from apive.local_agent.state import LocalAgentStateStore
from apive.storage.adapters.context import LOCAL_DEV_USER_ID
from tests.support.device_report_fixture import device_report
from tests.local_agent.test_daemon_service import FakeKeyring
from tests.local_agent.test_device_acquisition import _connect

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
SERVER = "https://stored.example"


# -- Lanes of the operations --


def test_every_operation_a_job_can_be_created_with_runs_in_exactly_one_lane() -> None:
    created = {
        *LOCAL_AGENT_SYNC_OPERATIONS,
        CREDENTIAL_KEY_OPERATION,
        CREDENTIAL_STORE_OPERATION,
        CREDENTIAL_CHECK_OPERATION,
        *admin_api.LOCAL_AGENT_SETUP_OPERATION_SOURCE_TYPES,
    }

    lanes = {operation: local_agent_lane(operation) for operation in created}

    assert {operation for operation, lane in lanes.items() if lane == LOCAL_AGENT_SYNC_LANE} == {
        "document_acquisition",
        "teams_sync",
    }
    assert {operation for operation, lane in lanes.items() if lane == LOCAL_AGENT_SETUP_LANE} == {
        "credential_key",
        "credential_store",
        "credential_check",
        "documentation_site_check",
        "local_markdown_pick_root",
        "teams_auth",
        "teams_auth_check",
        "teams_browse",
    }


# -- The store --


def _queue(database, job_id: str, operation: str, source_id: str, source_type: str) -> None:
    asyncio.run(
        database.insert_local_agent_job(
            workspace_id="default",
            job_id=job_id,
            source_id=source_id,
            source_type=source_type,
            operation=operation,
            payload={},
            created_by_user_id=LOCAL_DEV_USER_ID,
            execution_owner_user_id=LOCAL_DEV_USER_ID,
            now=NOW,
        )
    )


def _lease(database, lane):
    return asyncio.run(
        database.lease_local_agent_jobs(
            user_id=LOCAL_DEV_USER_ID,
            device=device_report(),
            acquisition_contracts=declared_acquisition_contracts(),
            limit=5,
            lease_seconds=60,
            lane=lane,
            now=NOW,
        )
    )


@pytest.fixture
def database(tmp_path):
    database = _connect(tmp_path / "lanes.db")
    try:
        yield database
    finally:
        asyncio.run(database.close())


def test_each_lane_leases_only_its_own_jobs_while_the_other_lane_holds_one_of_the_same_source(database) -> None:
    _queue(database, "laj-sync", "teams_sync", "src-teams", "teams")
    _queue(database, "laj-browse", "teams_browse", "src-teams", "teams")

    [sync] = _lease(database, LOCAL_AGENT_SYNC_LANE)
    [setup] = _lease(database, LOCAL_AGENT_SETUP_LANE)

    assert sync["job_id"] == "laj-sync"
    assert setup["job_id"] == "laj-browse"
    assert _lease(database, LOCAL_AGENT_SETUP_LANE) == []
    assert _lease(database, LOCAL_AGENT_SYNC_LANE) == []


def test_a_lease_without_a_lane_takes_a_setup_job_before_an_older_sync_job(database) -> None:
    _queue(database, "laj-sync", "teams_sync", "src-teams", "teams")
    _queue(database, "laj-browse", "teams_browse", "src-other", "teams")

    leased = asyncio.run(
        database.lease_local_agent_jobs(
            user_id=LOCAL_DEV_USER_ID,
            device=device_report(),
            acquisition_contracts=declared_acquisition_contracts(),
            limit=1,
            lease_seconds=60,
            now=NOW,
        )
    )

    assert [job["job_id"] for job in leased] == ["laj-browse"]


# -- The route --


class _CountingBroker:
    """A store that counts the reports the lease route records and leases nothing."""

    def __init__(self) -> None:
        self.recorded = 0
        self.lanes: list[str | None] = []

    async def record_local_agent_device(self, *, user_id, device) -> None:
        self.recorded += 1

    async def lease_local_agent_jobs(self, *, user_id, device, acquisition_contracts, limit, lease_seconds, lane):
        self.lanes.append(lane)
        return []


def _host_client(monkeypatch, broker) -> TestClient:
    from tests.server.test_local_agent_host_api import _host, _Workspaces

    return _host(broker, _Workspaces({}))


def test_the_lease_answer_names_the_lanes_and_records_the_report_once_however_long_it_waits(monkeypatch) -> None:
    broker = _CountingBroker()
    client = _host_client(monkeypatch, broker)

    answer = client.post(
        "/api/cloud/local-agent/jobs/lease",
        json={"limit": 1, "wait_seconds": 1, "lane": "setup", "device": device_report().to_payload()},
    )

    assert answer.status_code == 200, answer.text
    assert answer.json()["lanes"] == ["setup", "sync"]
    assert broker.recorded == 1
    assert len(broker.lanes) > 1
    assert set(broker.lanes) == {"setup"}


def test_the_lease_answer_names_the_sources_executed_when_it_answers_not_when_it_was_asked(monkeypatch) -> None:
    from tests.server.test_local_agent_host_api import OWNER, _host, _wiki, _Workspace, _Workspaces

    workspace = _Workspace(_wiki("src-staying"), _wiki("src-moving"))

    class _MovingBroker(_CountingBroker):
        async def lease_local_agent_jobs(self, **kwargs):
            # The Source moves to another device while the lease waits.
            workspace.sources[1]["execution_device_id"] = "dev-desk"
            return await super().lease_local_agent_jobs(**kwargs)

    client = _host(_MovingBroker(), _Workspaces({OWNER: {"team_alpha": workspace}}))

    answer = client.post(
        "/api/cloud/local-agent/jobs/lease",
        json={"limit": 1, "wait_seconds": 1, "lane": "sync", "device": device_report().to_payload()},
    )

    assert answer.status_code == 200, answer.text
    assert [source["id"] for source in answer.json()["sources"]] == ["src-staying"]


def test_a_lease_naming_another_lane_is_refused(monkeypatch) -> None:
    client = _host_client(monkeypatch, _CountingBroker())

    answer = client.post(
        "/api/cloud/local-agent/jobs/lease",
        json={"limit": 1, "lane": "urgent", "device": device_report().to_payload()},
    )

    assert answer.status_code == 422


# -- The runner --


class _Server:
    """A lease endpoint that hands out queued jobs by lane, naming the lanes it serves or not."""

    def __init__(self, *, serves_lanes: bool) -> None:
        self.serves_lanes = serves_lanes
        self.queued: dict[str | None, list[dict]] = {LOCAL_AGENT_SETUP_LANE: [], LOCAL_AGENT_SYNC_LANE: []}
        self.leases: list[tuple[str | None, int]] = []
        self.lock = threading.Lock()

    def queue(self, lane: str, job_id: str, operation: str) -> None:
        with self.lock:
            self.queued[lane].append({"job_id": job_id, "operation": operation, "attempt_count": 1})

    def lease(self, *, limit, wait_seconds, lease_seconds, lane):
        with self.lock:
            self.leases.append((lane, wait_seconds))
            if self.serves_lanes:
                lanes = [lane] if lane is not None else [LOCAL_AGENT_SETUP_LANE, LOCAL_AGENT_SYNC_LANE]
            else:
                lanes = [LOCAL_AGENT_SETUP_LANE, LOCAL_AGENT_SYNC_LANE]
            jobs = []
            for name in lanes:
                if self.queued[name] and not jobs:
                    jobs.append(self.queued[name].pop(0))
        answer = {"jobs": jobs}
        if self.serves_lanes:
            answer["lanes"] = [LOCAL_AGENT_SETUP_LANE, LOCAL_AGENT_SYNC_LANE]
        return answer


def _runner(tmp_path, server: _Server, handler) -> LocalAgentRunner:
    return LocalAgentRunner(
        state_store=LocalAgentStateStore(tmp_path / "state.json"),
        cloud_job_handler=handler,
        cloud_jobs_provider=server.lease,
        cloud_job_completer=lambda *args: {"ok": True},
        cloud_job_heartbeat=lambda *args, **kwargs: {"ok": True},
    )


def test_a_setup_job_runs_while_the_sync_lane_is_busy_with_a_long_acquisition(tmp_path) -> None:
    server = _Server(serves_lanes=True)
    server.queue(LOCAL_AGENT_SYNC_LANE, "laj-acquire", "document_acquisition")
    acquiring = threading.Event()
    keyed = threading.Event()

    def handler(job):
        if job["operation"] == "document_acquisition":
            acquiring.set()
            assert keyed.wait(5), "the setup job waited for the acquisition"
        else:
            keyed.set()
        return {}

    def queue_the_key() -> None:
        acquiring.wait(5)
        server.queue(LOCAL_AGENT_SETUP_LANE, "laj-key", "credential_key")

    threading.Thread(target=queue_the_key, daemon=True).start()
    _runner(tmp_path, server, handler).run_forever(
        poll_interval_seconds=1, cloud_job_wait_seconds=0, stop_after_iterations=1, sleep=lambda seconds: None
    )

    assert keyed.is_set()
    assert server.leases[0] == (LOCAL_AGENT_SYNC_LANE, 0)
    assert all(lane in {LOCAL_AGENT_SETUP_LANE, LOCAL_AGENT_SYNC_LANE} for lane, _ in server.leases)


def test_against_a_server_that_names_no_lanes_one_loop_leases_either_kind(tmp_path) -> None:
    server = _Server(serves_lanes=False)
    server.queue(LOCAL_AGENT_SETUP_LANE, "laj-key", "credential_key")
    handled: list[str] = []

    _runner(tmp_path, server, lambda job: handled.append(job["job_id"]) or {}).run_forever(
        poll_interval_seconds=1, cloud_job_wait_seconds=25, stop_after_iterations=2, sleep=lambda seconds: None
    )

    assert server.leases == [(LOCAL_AGENT_SYNC_LANE, 0), (None, 25)]
    assert handled == ["laj-key"]


def test_the_setup_lane_ends_when_answers_stop_naming_lanes_and_starts_when_they_name_them_again(tmp_path) -> None:
    server = _Server(serves_lanes=True)
    setup_lanes: set[threading.Thread] = set()
    lease = server.lease

    def leasing(*, limit, wait_seconds, lease_seconds, lane):
        if threading.current_thread().name == "apive-setup-lane":
            setup_lanes.add(threading.current_thread())
        return lease(limit=limit, wait_seconds=wait_seconds, lease_seconds=lease_seconds, lane=lane)

    server.lease = leasing
    iterations = iter(range(10))

    def between_iterations(seconds) -> None:
        index = next(iterations)
        if index == 0:
            assert _until(lambda: setup_lanes), "the setup lane did not start"
            server.serves_lanes = False
        elif index == 2:
            assert _until(lambda: not any(thread.is_alive() for thread in setup_lanes)), "the setup lane did not end"
            server.serves_lanes = True
        elif index == 3:
            assert _until(lambda: len(setup_lanes) == 2), "the setup lane did not start again"

    runner = _runner(tmp_path, server, lambda job: {})
    runner.run_forever(
        poll_interval_seconds=1, cloud_job_wait_seconds=0, stop_after_iterations=5, sleep=between_iterations
    )

    leased_lanes = [lane for lane, _ in server.leases]
    assert leased_lanes[0] == LOCAL_AGENT_SYNC_LANE
    assert None in leased_lanes
    assert len(setup_lanes) == 2


def _until(condition, seconds: float = 5.0) -> bool:
    done = threading.Event()
    for _ in range(int(seconds * 20)):
        if condition():
            return True
        done.wait(0.05)
    return bool(condition())


def test_both_lanes_record_their_results_without_losing_one(tmp_path) -> None:
    store = LocalAgentStateStore(tmp_path / "state.json")

    def record(lane: str) -> None:
        for index in range(40):
            store.record_result(f"{lane}:{index}", {"task_id": f"{lane}:{index}", "status": "success"})

    threads = [threading.Thread(target=record, args=(lane,)) for lane in ("setup", "sync")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(store.load()["tasks"]) == 80


# -- The order of lease answers --


@pytest.fixture
def credentials(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring())
    return device_credentials.device_credentials(SERVER)


def _answers(store, *, checks=None) -> DeviceLeaseAnswers:
    return DeviceLeaseAnswers(
        store,
        site_tokens=checks or SiteTokenChecks(store, open_gene=lambda *args: None, log=lambda message: None),
        log=lambda message: None,
    )


def test_an_answer_asked_for_before_a_credential_was_stored_neither_releases_it_nor_changes_the_readiness_view(
    credentials,
) -> None:
    answers = _answers(credentials)
    named = {"id": "src-kept", "type": "jira", "config": {"base_url": "https://jira.example.test"}}
    answers.observe({"jobs": [], "sources": [named]}, request=answers.request_number())
    stale = answers.request_number()
    credentials.set("src-new", {"pat": "entered"}, site=None)

    answers.observe({"jobs": [], "sources": []}, request=stale)

    assert credentials.get("src-new") == {"pat": "entered"}
    assert [source["id"] for source in answers.sources] == ["src-kept"]
    answers.observe({"jobs": [], "sources": []}, request=answers.request_number())
    assert credentials.get("src-new") is None
    assert answers.sources == ()


def test_an_answer_older_than_the_last_applied_one_is_not_applied(credentials) -> None:
    credentials.set("src-kept", {"pat": "kept"}, site=None)
    answers = _answers(credentials)
    older = answers.request_number()
    newer = answers.request_number()
    named = {"id": "src-kept", "type": "jira", "config": {"base_url": "https://jira.example.test"}}

    answers.observe({"jobs": [], "sources": [named]}, request=newer)
    answers.observe({"jobs": [], "sources": []}, request=older)

    assert credentials.get("src-kept") == {"pat": "kept"}
    assert [source["id"] for source in answers.sources] == ["src-kept"]


def test_the_token_checker_checks_again_when_a_credential_is_stored(credentials) -> None:
    checked = threading.Event()
    calls: list[int] = []

    class _Checks:
        def check(self, sources) -> None:
            calls.append(len(calls))
            if len(calls) > 1:
                checked.set()

    answers = _answers(credentials, checks=_Checks())
    stop = threading.Event()
    checker = threading.Thread(target=answers.check_site_tokens_until, args=(stop,), daemon=True)
    checker.start()
    try:
        credentials.set("src-new", {"pat": "entered"}, site=None)
        assert checked.wait(5)
    finally:
        stop.set()
        checker.join(5)
    assert not checker.is_alive()


def test_a_credential_read_while_another_lane_replaces_it_sees_the_old_or_the_new_one_whole(credentials) -> None:
    old, new = {"user": "old", "pat": "old"}, {"user": "new", "pat": "new"}
    credentials.set("src-a", old, site=None)
    done = threading.Event()
    seen: list[dict | None] = []

    def replace() -> None:
        for index in range(60):
            credentials.set("src-a", new if index % 2 == 0 else old, site=None)
        done.set()

    writer = threading.Thread(target=replace)
    writer.start()
    while not done.is_set():
        seen.append(credentials.get("src-a"))
    writer.join()

    assert seen
    assert all(read in (old, new) for read in seen)


def test_the_token_checker_keeps_checking_after_a_pass_fails(credentials) -> None:
    passes: list[int] = []
    logged: list[str] = []
    again = threading.Event()

    class _Checks:
        def check(self, sources) -> None:
            passes.append(len(passes))
            if len(passes) == 1:
                raise ValueError("Invalid device credential index")
            again.set()

    answers = DeviceLeaseAnswers(credentials, site_tokens=_Checks(), log=logged.append)
    stop = threading.Event()
    checker = threading.Thread(target=answers.check_site_tokens_until, args=(stop,), daemon=True)
    checker.start()
    try:
        credentials.set("src-new", {"pat": "entered"}, site=None)
        assert again.wait(5)
    finally:
        stop.set()
        checker.join(5)
    assert any("Invalid device credential index" in message for message in logged)


def test_a_single_run_checks_site_tokens_once_after_its_lease(tmp_path) -> None:
    server = _Server(serves_lanes=True)
    passes: list[bool] = []
    runner = _runner(tmp_path, server, lambda job: {})
    runner.background_work = lambda stop: passes.append(stop.is_set())

    runner.run_once()

    assert server.leases == [(None, 0)]
    assert passes == [True]


# -- The daemon, end to end --

JIRA_CONFIG = {"base_url": "https://jira.example.test", "auth_mode": "pat", "jql": "project = ACME"}
JIRA_SITE = device_credentials.CredentialSite(source_type="jira", origin="https://jira.example.test")
SITE_SOURCES = [
    {"id": "src-a", "type": "jira", "config": JIRA_CONFIG},
    {"id": "src-b", "type": "jira", "config": JIRA_CONFIG},
]


class _Provider:
    """A provider whose sign-in accepts every token, or waits until it is let go."""

    def __init__(self, *, answers: bool = True) -> None:
        self.answering = threading.Event()
        if answers:
            self.answering.set()
        self.asked = threading.Event()

    def gene(self, source_type, source_id, config):
        provider = self

        class _Gene:
            async def authenticate(self) -> None:
                provider.asked.set()
                await asyncio.to_thread(provider.answering.wait, 10)

            async def health_check(self) -> dict:
                return {"healthy": True}

            async def close(self) -> None:
                return None

        return _Gene()


def _daemon(tmp_path, server: _Server, credentials, provider: _Provider, handler) -> LocalAgentRunner:
    answers = DeviceLeaseAnswers(
        credentials,
        site_tokens=SiteTokenChecks(credentials, open_gene=provider.gene, log=lambda message: None),
        log=lambda message: None,
    )

    def lease(*, limit, wait_seconds, lease_seconds, lane):
        request = answers.request_number()
        answer = {
            **server.lease(limit=limit, wait_seconds=wait_seconds, lease_seconds=lease_seconds, lane=lane),
            "sources": SITE_SOURCES,
        }
        answers.observe(answer, request=request)
        return answer

    runner = _runner(tmp_path, server, handler)
    runner.cloud_jobs_provider = lease
    runner.background_work = answers.check_site_tokens_until
    return runner


def _run_in_background(runner: LocalAgentRunner) -> threading.Thread:
    thread = threading.Thread(
        target=runner.run_forever,
        kwargs={"poll_interval_seconds": 1, "stop_after_iterations": 1, "sleep": lambda seconds: None},
        daemon=True,
    )
    thread.start()
    return thread


def test_a_sites_token_a_setup_job_stores_is_checked_with_its_other_sources_while_both_lanes_are_busy(
    tmp_path, credentials
) -> None:
    server = _Server(serves_lanes=True)
    server.queue(LOCAL_AGENT_SYNC_LANE, "laj-acquire", "document_acquisition")
    server.queue(LOCAL_AGENT_SETUP_LANE, "laj-store", "credential_store")
    release = threading.Event()

    def handler(job):
        if job["operation"] == "credential_store":
            credentials.set_site(JIRA_SITE, {"pat": "entered"}, source_id="src-a")
        assert release.wait(10)
        return {}

    daemon = _run_in_background(_daemon(tmp_path, server, credentials, _Provider(), handler))
    try:
        checked = False
        for _ in range(50):
            token = credentials.token_of("src-b", "jira", JIRA_CONFIG)
            if token is not None and token.check == "accepted":
                checked = True
                break
            threading.Event().wait(0.1)
        assert checked, "the site's other Source was not checked while both lanes were busy"
    finally:
        release.set()
        daemon.join(10)


def test_a_provider_that_does_not_answer_a_token_check_delays_no_lease(tmp_path, credentials) -> None:
    credentials.set_site(JIRA_SITE, {"pat": "entered"}, source_id="src-a")
    provider = _Provider(answers=False)
    server = _Server(serves_lanes=True)
    server.queue(LOCAL_AGENT_SYNC_LANE, "laj-acquire", "document_acquisition")
    keyed, release = threading.Event(), threading.Event()

    def handler(job):
        if job["operation"] == "credential_key":
            keyed.set()
            return {}
        assert release.wait(10)
        return {}

    daemon = _run_in_background(_daemon(tmp_path, server, credentials, provider, handler))
    try:
        assert provider.asked.wait(5)
        server.queue(LOCAL_AGENT_SETUP_LANE, "laj-key", "credential_key")
        assert keyed.wait(5), "a setup job waited for a token check"
    finally:
        provider.answering.set()
        release.set()
        daemon.join(10)
