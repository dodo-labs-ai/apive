"""Persistent browser boundary for silent-first Jira SSO renewal."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import hashlib
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Protocol
from urllib.parse import urlsplit

from apive.auth.browser_preflight import ChromeUnavailable, browser_preflight, resolve_chrome_launch_options
from apive.auth.browser_session import BrowserCaptureOperationalError
from apive.auth.jira_auth import JiraAuthSessionError, JiraAuthSessionMissingError, read_jira_principal
from apive.paths import resolve_paths
from apive.private_file import atomic_write

logger = logging.getLogger(__name__)

JIRA_MYSELF_PATH = "/rest/api/2/myself"
JIRA_PROFILE_BROWSER = "Apive Chrome profile"
# The keychain entries already on users' computers carry this service name.
JIRA_KEYCHAIN_SERVICE = "memforge-jira-browser-session"
_PROFILE_LOCKS: dict[Path, threading.Lock] = {}
_PROFILE_LOCKS_GUARD = threading.Lock()


class JiraBrowserCaptureStatus(StrEnum):
    CAPTURED = "captured"
    INTERACTION_REQUIRED = "interaction_required"
    FAILED = "failed"


@dataclass(frozen=True)
class JiraBrowserCapture:
    status: JiraBrowserCaptureStatus
    cookie_header: str | None = None
    browser: str | None = None
    detail: str | None = None
    error_code: str | None = None

    @classmethod
    def captured(cls, cookie_header: str) -> JiraBrowserCapture:
        return cls(
            status=JiraBrowserCaptureStatus.CAPTURED,
            cookie_header=cookie_header,
            browser=JIRA_PROFILE_BROWSER,
        )

    @classmethod
    def interaction_required(cls, detail: str | None = None) -> JiraBrowserCapture:
        return cls(status=JiraBrowserCaptureStatus.INTERACTION_REQUIRED, detail=detail)

    @classmethod
    def failed(cls, detail: str, error_code: str = "browser_capture_failed") -> JiraBrowserCapture:
        return cls(status=JiraBrowserCaptureStatus.FAILED, detail=detail, error_code=error_code)


class JiraBrowserSessionProtocol(Protocol):
    def capture(
        self,
        *,
        origin: str,
        interactive: bool,
        timeout_seconds: int,
        poll_interval_seconds: float,
        rejected_cookie_hashes: set[str],
    ) -> JiraBrowserCapture: ...

    def store(self, *, origin: str, cookie_header: str) -> None: ...


class BrowserLauncherProtocol(Protocol):
    def launch_persistent_context(self, profile_dir: Path, *, headless: bool) -> Any: ...


class JiraCookieStoreProtocol(Protocol):
    def load(self, origin: str) -> str | None: ...

    def save(self, origin: str, cookie_header: str) -> None: ...

    def delete(self, origin: str) -> None: ...


class JiraBrowserSession:
    def __init__(
        self,
        *,
        profile_root: Path | None = None,
        browser_launcher: BrowserLauncherProtocol | None = None,
        cookie_store: JiraCookieStoreProtocol | None = None,
    ) -> None:
        self._profile_root = profile_root or resolve_paths().browser_profiles_dir / "jira"
        self._browser_launcher = browser_launcher or PlaywrightBrowserLauncher()
        self._cookie_store = cookie_store or KeyringJiraCookieStore()

    def capture(
        self,
        *,
        origin: str,
        interactive: bool,
        timeout_seconds: int,
        poll_interval_seconds: float,
        rejected_cookie_hashes: set[str],
    ) -> JiraBrowserCapture:
        if isinstance(self._browser_launcher, PlaywrightBrowserLauncher):
            check = browser_preflight()
            if not check.ok:
                return JiraBrowserCapture.failed(check.message, check.code)
        profile_dir = jira_profile_dir(self._profile_root, origin)
        profile_dir.mkdir(parents=True, exist_ok=True)
        profile_dir.chmod(0o700)

        with _profile_lock(profile_dir):
            atomic_write(profile_dir / ".apive-origin", origin.encode("utf-8"))
            return self._capture_locked(
                profile_dir=profile_dir,
                origin=origin,
                interactive=interactive,
                timeout_seconds=timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                rejected_cookie_hashes=rejected_cookie_hashes,
            )

    def _capture_locked(
        self,
        *,
        profile_dir: Path,
        origin: str,
        interactive: bool,
        timeout_seconds: int,
        poll_interval_seconds: float,
        rejected_cookie_hashes: set[str],
    ) -> JiraBrowserCapture:

        try:
            context = self._browser_launcher.launch_persistent_context(
                profile_dir,
                headless=not interactive,
            )
        except ChromeUnavailable as exc:
            return JiraBrowserCapture.failed(str(exc), exc.code)
        except Exception as exc:
            logger.debug("Unable to launch the Jira browser session: %s", exc)
            return JiraBrowserCapture.failed(
                "Close other Apive Chrome windows and retry Jira sign-in.", "browser_launch_failed"
            )

        request_url = f"{origin.rstrip('/')}{JIRA_MYSELF_PATH}"
        try:
            store_error = None
            try:
                stored_cookie = self._cookie_store.load(origin)
            except BrowserCaptureOperationalError as exc:
                store_error = exc
                stored_cookie = None
            if stored_cookie:
                context.add_cookies(_cookies_from_header(origin, stored_cookie))
            page = context.new_page()
            try:
                response = page.goto(request_url, wait_until="domcontentloaded", timeout=60_000)
                if response is not None and response.status >= 400 and response.status != 401:
                    return JiraBrowserCapture.failed("Check Jira access in Chrome and retry sign-in.")
            except Exception as exc:
                logger.debug("Unable to load Jira for session renewal: %s", exc)
                return JiraBrowserCapture.failed("Check that Chrome can reach Jira and retry sign-in.")

            deadline = time.monotonic() + max(int(timeout_seconds), 0)
            while True:
                cookie_header = _cookie_header_from_context(context, request_url)
                if cookie_header and _cookie_hash(cookie_header) not in rejected_cookie_hashes:
                    if not context.jira_session_is_active(request_url):
                        rejected_cookie_hashes.add(_cookie_hash(cookie_header))
                    else:
                        try:
                            self._cookie_store.save(origin, cookie_header)
                        except Exception as exc:
                            logger.warning("Unable to update the Jira browser session in the keyring: %s", exc)
                        return JiraBrowserCapture.captured(cookie_header)
                if time.monotonic() >= deadline:
                    break
                page.wait_for_timeout(max(int(poll_interval_seconds * 1000), 100))

            if store_error:
                raise store_error
            if not interactive:
                return JiraBrowserCapture.interaction_required(
                    "The Jira browser profile requires interactive reauthentication"
                )
            return JiraBrowserCapture.interaction_required(
                "Jira sign-in was not completed before the authentication window timed out"
            )
        finally:
            context.close()

    def store(self, *, origin: str, cookie_header: str) -> None:
        profile_dir = jira_profile_dir(self._profile_root, origin)
        profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _profile_lock(profile_dir):
            atomic_write(profile_dir / ".apive-origin", origin.encode("utf-8"))
            self._cookie_store.save(origin, cookie_header)

    def forget(self, *, origin: str) -> None:
        self._cookie_store.delete(origin)


def _profile_lock(profile_dir: Path) -> threading.Lock:
    resolved = profile_dir.resolve()
    with _PROFILE_LOCKS_GUARD:
        return _PROFILE_LOCKS.setdefault(resolved, threading.Lock())


def jira_profile_dir(profile_root: Path, origin: str) -> Path:
    parsed = urlsplit(origin)
    host = parsed.hostname or "jira"
    safe_host = re.sub(r"[^a-zA-Z0-9._-]+", "-", host).strip("-") or "jira"
    origin_hash = hashlib.sha256(origin.encode("utf-8")).hexdigest()[:10]
    return profile_root / f"{safe_host}-{origin_hash}"


def _cookie_header_from_context(context: Any, request_url: str) -> str:
    now = time.time()
    pairs: list[str] = []
    for cookie in context.cookies([request_url]):
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        expires = cookie.get("expires")
        if not name or not value:
            continue
        if isinstance(expires, (int, float)) and expires > 0 and expires <= now:
            continue
        pairs.append(f"{name}={value}")
    return "; ".join(dict.fromkeys(pairs))


def _cookies_from_header(origin: str, cookie_header: str) -> list[dict[str, str]]:
    cookies: list[dict[str, str]] = []
    for pair in cookie_header.split(";"):
        name, separator, value = pair.strip().partition("=")
        if separator and name and value:
            cookies.append({"name": name, "value": value, "url": origin})
    return cookies


def _cookie_hash(cookie_header: str) -> str:
    return hashlib.sha256(cookie_header.encode("utf-8")).hexdigest()


class PlaywrightBrowserLauncher:
    def launch_persistent_context(self, profile_dir: Path, *, headless: bool) -> Any:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright is required for Jira browser authentication") from exc

        options = resolve_chrome_launch_options()
        playwright = sync_playwright().start()
        try:
            context = playwright.chromium.launch_persistent_context(
                str(profile_dir),
                **options.as_kwargs(),
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception:
            playwright.stop()
            raise
        return _PlaywrightContext(context, playwright)


class KeyringJiraCookieStore:
    def load(self, origin: str) -> str | None:
        try:
            import keyring

            return keyring.get_password(JIRA_KEYCHAIN_SERVICE, origin)
        except Exception as exc:
            raise BrowserCaptureOperationalError(
                "cookie_store_unavailable", "Unlock the keyring and retry Jira sign-in in Chrome."
            ) from exc

    def save(self, origin: str, cookie_header: str) -> None:
        import keyring

        keyring.set_password(JIRA_KEYCHAIN_SERVICE, origin, cookie_header)

    def delete(self, origin: str) -> None:
        import keyring

        try:
            keyring.delete_password(JIRA_KEYCHAIN_SERVICE, origin)
        except keyring.errors.PasswordDeleteError:
            pass


class _PlaywrightContext:
    def __init__(self, context: Any, playwright: Any) -> None:
        self._context = context
        self._playwright = playwright

    def new_page(self) -> Any:
        return self._context.new_page()

    def cookies(self, urls: list[str]) -> list[dict[str, Any]]:
        return self._context.cookies(urls)

    def add_cookies(self, cookies: list[dict[str, str]]) -> None:
        self._context.add_cookies(cookies)

    def jira_session_is_active(self, request_url: str) -> bool:
        response = self._context.request.get(request_url, timeout=30_000)
        response_url = getattr(response, "url", "")
        try:
            read_jira_principal(
                response.status,
                response.headers.get("content-type", ""),
                response.json,
                lambda: response.text(),
                url=response_url if isinstance(response_url, str) else "",
                request_url=request_url,
                headers=response.headers,
            )
        except JiraAuthSessionMissingError:
            return False
        except JiraAuthSessionError as exc:
            raise BrowserCaptureOperationalError(
                "browser_capture_failed", "Check Jira access in Chrome and retry validation."
            ) from exc
        return True

    def close(self) -> None:
        try:
            self._context.close()
        finally:
            self._playwright.stop()
