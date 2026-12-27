from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from apive.local_agent.device_report import DeviceBrowserCapability, DeviceReport
from apive.storage.database import Database
from tests.support.device_report_fixture import device_report

NOW = datetime.now(timezone.utc)
OLD = device_report(device_id="old")
A = replace(device_report(device_id="a"), browser=DeviceBrowserCapability(False, True, "not_found"))
B = replace(device_report(device_id="b"), browser=DeviceBrowserCapability(True, False, "available"))


@pytest.mark.parametrize("bad", [0, 1, "true", "false", [], {}, None])
@pytest.mark.parametrize("key", ["playwright", "cookie_reader", "chrome"])
def test_strict_capabilities(key, bad):
    with pytest.raises(ValueError):
        DeviceBrowserCapability.from_payload({**A.browser.to_payload(), key: bad})


def test_mixed_reports_and_operation_predicates():
    assert DeviceReport.from_payload(OLD.to_payload()).browser is None
    assert B.browser.can_renew_teams and B.browser.can_capture_jira_persistent and not B.browser.complete
    assert A.browser.can_read_jira_system_cookies and A.browser.can_capture_jira_browser
    assert not A.browser.can_renew_teams and not A.browser.packages_installed
    assert replace(B.browser, cookie_reader=True).complete
    with pytest.raises(ValueError):
        DeviceReport.from_payload(dict(OLD.to_payload(), browser="true"))


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "jobs.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def queue(db, operation, job="one", pin=None, source="chat"):
    await db.insert_local_agent_job(
        job_id=job,
        source_id=source,
        source_type="teams",
        operation=operation,
        payload={},
        created_by_user_id="owner",
        execution_owner_user_id="owner",
        workspace_id="ws",
        device_id=pin,
        now=NOW,
    )


async def online(db, *devices, now=NOW):
    for device in devices:
        await db.record_local_agent_device(user_id="owner", device=device, now=now)


async def lease(db, device, now=NOW):
    await online(db, device, now=now)
    return [
        job["job_id"]
        for job in await db.lease_local_agent_jobs(
            user_id="owner", device=device, acquisition_contracts={}, limit=1, lease_seconds=60, now=now
        )
    ]


async def finish(db, job, success=True, authenticated=True):
    assert await db.complete_local_agent_job(
        job_id=job,
        user_id="owner",
        device_id="a",
        attempt_count=1,
        status="succeeded" if success else "failed",
        result={"authenticated": authenticated},
        error=None if success else "failed",
        retryable=not success,
        now=NOW,
    )


@pytest.mark.parametrize("operation", ["teams_auth", "teams_sync", "teams_browse", "teams_auth_check"])
async def test_preference_precedes_limit_and_honors_pin(db, operation):
    await online(db, B)
    await queue(db, operation, "a")
    await queue(db, operation, "b", pin="a", source="other")
    assert await lease(db, A) == ["b"]
    assert (await db.get_local_agent_job("a"))["attempt_count"] == 0
    assert await lease(db, B) == ["a"]


@pytest.mark.parametrize(
    "history,authenticated",
    [("teams_sync", True), ("teams_auth", True), ("teams_auth_check", True), ("teams_auth_check", False)],
)
async def test_working_sessions_precede_browser_until_failed_retry(db, history, authenticated):
    await queue(db, history)
    assert await lease(db, A) == ["one"]
    await finish(db, "one", authenticated=authenticated)
    await online(db, B)
    await queue(db, "teams_sync", "two")
    if not authenticated:
        assert await lease(db, B) == ["two"]
        return
    assert await lease(db, B) == []
    assert await lease(db, A) == ["two"]
    await finish(db, "two", success=False)
    retry = datetime.fromisoformat((await db.get_local_agent_job("two"))["next_attempt_at"])
    await online(db, B, now=retry)
    assert await lease(db, A, now=retry) == []
    assert await lease(db, B, now=retry) == ["two"]


async def test_unknown_devices_and_stale_cutoff(db):
    await queue(db, "teams_auth")
    await online(db, OLD)
    assert await lease(db, A, NOW + timedelta(seconds=90)) == []
    assert await lease(db, A, NOW + timedelta(seconds=91)) == ["one"]
    await queue(db, "teams_sync", "two")
    await online(db, OLD)
    assert await lease(db, A) == ["two"]


async def test_all_legacy_devices_lease_without_preference(db):
    await online(db, replace(OLD, device_id="other"))
    await queue(db, "teams_auth")
    assert await lease(db, OLD) == ["one"]


async def test_expired_auth_attempt_still_prefers_the_only_capable_device(db):
    await queue(db, "teams_auth")
    assert await lease(db, B) == ["one"]
    later = NOW + timedelta(seconds=61)
    assert await lease(db, A, later) == []
    assert await lease(db, B, later) == ["one"]


async def test_latest_source_sync_beats_another_sources_more_recent_auth(db):
    await queue(db, "teams_sync", job="sync")
    assert await lease(db, A) == ["sync"]
    await finish(db, "sync")
    await queue(db, "teams_auth", job="signin", source="other")
    assert await lease(db, B) == ["signin"]
    assert await db.complete_local_agent_job(
        job_id="signin",
        user_id="owner",
        device_id="b",
        attempt_count=1,
        status="succeeded",
        result={"authenticated": True},
        error=None,
        now=NOW + timedelta(seconds=1),
    )
    await queue(db, "teams_sync", job="new")
    later = NOW + timedelta(seconds=2)
    assert await lease(db, B, later) == []
    assert await lease(db, A, later) == ["new"]


async def test_capable_tie_break(db):
    other = replace(B, device_id="c")
    await online(db, B)
    await queue(db, "teams_browse")
    assert await lease(db, other) == []
    assert await lease(db, B) == ["one"]


async def test_cached_session_offline_failover(db):
    await queue(db, "teams_sync", job="sync", pin="a")
    assert await lease(db, A) == ["sync"]
    await finish(db, "sync")
    await queue(db, "teams_sync", job="after")
    assert await lease(db, B, NOW + timedelta(seconds=90)) == []
    assert await lease(db, B, NOW + timedelta(seconds=91)) == ["after"]
