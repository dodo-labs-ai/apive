"""Client-side Jira browser-session capture.

This module runs on the user's machine (the CLI), where the signed-in browser
lives. It reads the local browser cookie store and produces a Cookie header for
exactly one Jira origin. The server never imports this module, so it never
depends on ``browser_cookie3``.
"""

from __future__ import annotations

import asyncio
import configparser
import hashlib
import inspect
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from apive.auth.browser_session import (
    BrowserCaptureError,
    BrowserCaptureOperationalError,
    BrowserPrerequisiteMissingError,
)
from apive.auth.jira_auth import (
    JiraAuthSessionError,
    JiraAuthSessionMissingError,
    canonical_jira_origin,
    validate_jira_cookie_session,
)
from apive.auth.jira_browser_session import (
    JiraBrowserCaptureStatus,
    JiraBrowserSession,
    JiraBrowserSessionProtocol,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JiraCaptureResult:
    origin: str
    cookie_header: str
    browser: str | None
    principal: dict[str, Any]


async def capture_and_prevalidate(
    base_url: str,
    *,
    browser: str | None = None,
    tls_config: dict[str, Any] | None = None,
    extractor: Callable[[str, str | None], tuple[str, str]] | None = None,
    validator: Callable[..., Any] | None = None,
    interactive: bool = False,
    browser_session: JiraBrowserSessionProtocol | None = None,
    silent_timeout_seconds: int = 3,
    interactive_timeout_seconds: int = 300,
    poll_interval_seconds: float = 0.5,
) -> JiraCaptureResult:
    """Acquire and validate one Jira session, preferring silent renewal.

    The persistent Apive browser profile is tried headlessly first. A signed-in
    system browser is the second silent path. Only an explicit interactive caller
    may open the persistent profile for visible SSO reauthentication.
    """
    origin = canonical_jira_origin(base_url)
    extract = extractor or extract_browser_cookie_header
    validate = validator or validate_jira_cookie_session
    session = browser_session or JiraBrowserSession()
    rejected_cookie_hashes: set[str] = set()
    unavailable: list[BrowserCaptureError] = []
    missing_details: list[str] = []

    async def validated_result(cookie_header: str, browser_name: str | None) -> JiraCaptureResult | None:
        try:
            result = validate(origin, cookie_header, tls_config)
            principal = await result if inspect.isawaitable(result) else result
        except JiraAuthSessionMissingError as exc:
            rejected_cookie_hashes.add(_cookie_hash(cookie_header))
            missing_details.append(str(exc))
            return None
        except (JiraAuthSessionError, httpx.HTTPError):
            unavailable.append(
                BrowserCaptureOperationalError(
                    "browser_capture_failed", "Check Jira access in Chrome and retry validation."
                )
            )
            return None
        return JiraCaptureResult(
            origin=origin,
            cookie_header=cookie_header,
            browser=browser_name,
            principal=principal,
        )

    async def profile(visible: bool) -> JiraCaptureResult | None:
        try:
            attempt = await asyncio.to_thread(
                session.capture,
                origin=origin,
                interactive=visible,
                timeout_seconds=interactive_timeout_seconds if visible else silent_timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                rejected_cookie_hashes=rejected_cookie_hashes,
            )
        except BrowserCaptureError as exc:
            unavailable.append(exc)
            return None
        except Exception:
            unavailable.append(
                BrowserCaptureOperationalError(
                    "browser_capture_failed", "Check the Apive Chrome profile and Jira connection, then retry."
                )
            )
            return None
        if attempt.status is JiraBrowserCaptureStatus.CAPTURED and attempt.cookie_header:
            return await validated_result(attempt.cookie_header, attempt.browser)
        elif attempt.status is JiraBrowserCaptureStatus.FAILED:
            code = attempt.error_code or "browser_capture_failed"
            error = (
                BrowserPrerequisiteMissingError
                if code in {"browser_extra_missing", "chrome_not_found", "chrome_path_invalid", "cookie_reader_missing"}
                else BrowserCaptureOperationalError
            )
            unavailable.append(error(code, attempt.detail or "Check Chrome and retry Jira sign-in."))
        elif attempt.detail:
            missing_details.append(attempt.detail)
        return None

    if captured := await profile(False):
        return captured
    can_open = not any(isinstance(e, BrowserPrerequisiteMissingError) for e in unavailable)
    try:
        cookie_header, browser_name = await asyncio.to_thread(extract, origin, browser)
    except BrowserCaptureError as exc:
        unavailable.append(exc)
    except JiraAuthSessionMissingError as exc:
        missing_details.append(str(exc))
    else:
        if captured := await validated_result(cookie_header, browser_name):
            try:
                await asyncio.to_thread(session.store, origin=origin, cookie_header=cookie_header)
            except Exception as exc:
                logger.warning("Unable to persist the validated Jira session in the browser profile: %s", exc)
            return captured

    if interactive and can_open and (captured := await profile(True)):
        return captured

    if not rejected_cookie_hashes and unavailable:
        raise next((e for e in unavailable if isinstance(e, BrowserPrerequisiteMissingError)), unavailable[0])
    detail = next((value for value in reversed(missing_details) if value), "No active Jira session was found")
    raise JiraAuthSessionMissingError(detail)


def _cookie_hash(cookie_header: str) -> str:
    return hashlib.sha256(cookie_header.encode("utf-8")).hexdigest()


def extract_browser_cookie_header(origin: str, browser: str | None = None) -> tuple[str, str]:
    """Extract a Cookie header for exactly one Jira origin from local browser storage."""
    try:
        import browser_cookie3
    except ImportError as exc:
        from apive.auth.browser_preflight import browser_install_instruction

        raise BrowserPrerequisiteMissingError("cookie_reader_missing", browser_install_instruction()) from exc
    except OSError as exc:
        raise BrowserCaptureOperationalError(
            "cookie_store_unavailable", "Repair the browser cookie reader's native libraries or sign in with Chrome."
        ) from exc

    parsed_origin = urlsplit(canonical_jira_origin(origin))
    hostname = parsed_origin.hostname
    if not hostname:
        raise ValueError("Jira origin must include a host")

    browser_loaders = _browser_loaders(browser_cookie3, browser)
    store_failed = False
    for browser_name, loader in browser_loaders:
        try:
            cookie_header = _cookie_header_from_jar(
                loader(domain_name=hostname),
                hostname=hostname,
                request_path="/rest/api/2/myself",
                is_https=parsed_origin.scheme == "https",
            )
            if cookie_header:
                return cookie_header, browser_name
            dotted_header = _cookie_header_from_jar(
                loader(domain_name=f".{hostname}"),
                hostname=hostname,
                request_path="/rest/api/2/myself",
                is_https=parsed_origin.scheme == "https",
            )
            if dotted_header:
                return dotted_header, browser_name
        except Exception as exc:
            if not browser and _missing_browser_profile(browser_cookie3, browser_name, exc):
                continue
            store_failed = True

    if store_failed or not browser_loaders:
        raise BrowserCaptureOperationalError(
            "cookie_store_unavailable",
            "Allow access to the browser cookie store and keyring, then retry Jira sign-in or select --browser chrome.",
        )
    raise JiraAuthSessionMissingError(f"No active Jira browser session cookies were found for {hostname}.")


def _browser_profile_roots(name: str) -> list[Path]:
    home = Path.home()
    if sys.platform == "darwin":
        support = home / "Library" / "Application Support"
        mapping = {
            "Chrome": [support / "Google" / f"Chrome{ch}" for ch in ("", " Beta", " Dev")],
            "Edge": [support / f"Microsoft Edge{ch}" for ch in ("", " Beta", " Dev", " Canary")],
            "Brave": [support / "BraveSoftware" / f"Brave-Browser{ch}" for ch in ("", "-Beta", "-Dev", "-Nightly")],
            "Firefox": [support / "Firefox"],
            "Safari": [home / "Library" / "Containers" / "com.apple.Safari" / "Data" / "Library" / "Cookies", home / "Library" / "Cookies"],
        }
        return mapping.get(name, [])
    if sys.platform == "win32":
        local = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else home / "AppData" / "Local"
        roaming = Path(os.environ["APPDATA"]) if os.environ.get("APPDATA") else home / "AppData" / "Roaming"
        mapping = {
            "Chrome": [local / "Google" / f"Chrome{ch}" / "User Data" for ch in ("", " Beta", " Dev")],
            "Edge": [local / "Microsoft" / f"Edge{ch}" / "User Data" for ch in ("", " Beta", " Dev", " SxS")],
            "Brave": [local / "BraveSoftware" / f"Brave-Browser{ch}" / "User Data" for ch in ("", "-Beta", "-Dev", "-Nightly")],
            "Firefox": [roaming / "Mozilla" / "Firefox", local / "Mozilla" / "Firefox"],
            "Safari": [],
        }
        return mapping.get(name, [])
    config = home / ".config"
    flatpak = home / ".var" / "app"
    mapping = {
        "Chrome": [
            *(config / f"google-chrome{ch}" for ch in ("", "-beta", "-unstable")),
            *(flatpak / "com.google.Chrome" / "config" / f"google-chrome{ch}" for ch in ("", "-beta", "-unstable")),
        ],
        "Edge": [
            *(config / f"microsoft-edge{ch}" for ch in ("", "-beta", "-dev")),
            *(flatpak / "com.microsoft.Edge" / "config" / f"microsoft-edge{ch}" for ch in ("", "-beta", "-dev")),
        ],
        "Brave": [
            *(config / "BraveSoftware" / f"Brave-Browser{ch}" for ch in ("", "-Beta", "-Dev", "-Nightly")),
            *(flatpak / "com.brave.Browser" / "config" / "BraveSoftware" / f"Brave-Browser{ch}" for ch in ("", "-Beta", "-Dev", "-Nightly")),
        ],
        "Firefox": [home / "snap" / "firefox" / "common" / ".mozilla" / "firefox", home / ".mozilla" / "firefox"],
        "Safari": [],
    }
    return mapping.get(name, [])


def _path_inaccessible(path: Path, *, check_dir: bool = False) -> bool:
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    if check_dir and os.path.isdir(path):
        try:
            with os.scandir(path) as entries:
                next(entries, None)
        except PermissionError:
            return True
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True
    elif not os.path.isdir(path) and st.st_mode and not os.access(path, os.R_OK):
        return True
    return False


def _browser_profile_inaccessible(name: str) -> bool:
    """Return True when a candidate cookie store exists or cannot be traversed due to permissions."""
    for root in _browser_profile_roots(name):
        if _path_inaccessible(root, check_dir=True):
            return True
        if not root.exists():
            continue
        if name == "Safari":
            if _path_inaccessible(root / "Cookies.binarycookies"):
                return True
            continue
        if name == "Firefox":
            profiles_ini = root / "profiles.ini"
            if _path_inaccessible(profiles_ini):
                return True
            if profiles_ini.is_file():
                parser = configparser.ConfigParser(interpolation=None)
                try:
                    with profiles_ini.open("r", encoding="utf-8") as handle:
                        parser.read_file(handle)
                    profile_dirs: list[Path] = []
                    for section in parser.sections():
                        raw_path = parser.get(section, "Path", fallback="").strip()
                        if not raw_path:
                            continue
                        is_relative = parser.get(section, "IsRelative", fallback="1").strip()
                        profile_dirs.append(Path(raw_path) if is_relative == "0" else root / raw_path)
                except (OSError, UnicodeDecodeError, configparser.Error):
                    return True
                for profile_dir in profile_dirs:
                    if _path_inaccessible(profile_dir, check_dir=True) or _path_inaccessible(
                        profile_dir / "cookies.sqlite"
                    ):
                        return True
            for sub in (root, root / "Profiles"):
                if _path_inaccessible(sub, check_dir=True):
                    return True
                if sub.is_dir():
                    try:
                        entries = list(os.scandir(sub))
                    except OSError:
                        return True
                    for entry in entries:
                        if entry.is_dir():
                            profile_dir = Path(entry.path)
                            if _path_inaccessible(profile_dir, check_dir=True) or _path_inaccessible(
                                profile_dir / "cookies.sqlite"
                            ):
                                return True
            continue
        # Chromium-based browsers (Chrome, Edge, Brave)
        try:
            entries = list(os.scandir(root))
        except OSError:
            return True
        for entry in entries:
            if entry.name == "Default" or entry.name.startswith("Profile "):
                profile_dir = Path(entry.path)
                if _path_inaccessible(profile_dir, check_dir=True):
                    return True
                for cookie_candidate in (profile_dir / "Cookies", profile_dir / "Network", profile_dir / "Network" / "Cookies"):
                    if _path_inaccessible(cookie_candidate, check_dir=cookie_candidate.name == "Network"):
                        return True
    return False


def _missing_browser_profile(browser_cookie3: Any, name: str, exc: Exception) -> bool:
    # browser_cookie3 uses glob.glob (which swallows PermissionError) and shares BrowserCookieError
    # across absent profiles and decryption failures. Confirm no candidate profile is access-denied.
    if isinstance(exc, PermissionError):
        return False
    if isinstance(exc, FileNotFoundError):
        absent_msg = not exc.filename or Path(exc.filename).name in {"Cookies", "cookies.sqlite", "Cookies.binarycookies"}
    else:
        absent_msg = isinstance(exc, getattr(browser_cookie3, "BrowserCookieError", ())) and str(exc) in {
            f"Failed to find cookies for {name} browser",
            f"Could not find {name} profile directory",
            f"Failed to find {name} cookie file",
            "Can not find Safari cookie file",
        }
    return absent_msg and not _browser_profile_inaccessible(name)


def _browser_loaders(browser_cookie3: Any, browser: str | None) -> list[tuple[str, Callable[..., CookieJar]]]:
    candidates = [
        ("Chrome", "chrome"),
        ("Edge", "edge"),
        ("Firefox", "firefox"),
        ("Safari", "safari"),
        ("Brave", "brave"),
    ]
    if browser:
        wanted = browser.strip().lower()
        candidates = [candidate for candidate in candidates if candidate[1] == wanted]
        if not candidates:
            raise ValueError(f"Unsupported browser for Jira session extraction: {browser}")
    loaders: list[tuple[str, Callable[..., CookieJar]]] = []
    for display_name, attr_name in candidates:
        if not browser and attr_name == "safari" and sys.platform != "darwin":
            continue
        loader = getattr(browser_cookie3, attr_name, None)
        if loader:
            loaders.append((display_name, loader))
    return loaders


def _cookie_header_from_jar(
    cookie_jar: CookieJar,
    *,
    hostname: str,
    request_path: str,
    is_https: bool,
) -> str:
    now = datetime.now(timezone.utc).timestamp()
    pairs: list[str] = []
    for cookie in cookie_jar:
        if not cookie.name or not cookie.value:
            continue
        if cookie.expires is not None and cookie.expires <= now:
            continue
        if cookie.secure and not is_https:
            continue
        if not _cookie_domain_matches(
            hostname,
            cookie.domain,
            domain_specified=bool(cookie.domain_specified),
        ):
            continue
        if not _cookie_path_matches(request_path, cookie.path or "/"):
            continue
        pairs.append(f"{cookie.name}={cookie.value}")
    return "; ".join(dict.fromkeys(pairs))


def _cookie_domain_matches(hostname: str, cookie_domain: str, *, domain_specified: bool) -> bool:
    domain = (cookie_domain or "").lower().lstrip(".")
    host = hostname.lower()
    if not domain_specified:
        return host == domain
    return host == domain or host.endswith(f".{domain}")


def _cookie_path_matches(request_path: str, cookie_path: str) -> bool:
    normalized_cookie_path = cookie_path if cookie_path.startswith("/") else f"/{cookie_path}"
    normalized_request_path = request_path if request_path.startswith("/") else f"/{request_path}"
    if normalized_cookie_path == "/":
        return True
    if normalized_request_path == normalized_cookie_path:
        return True
    if not normalized_request_path.startswith(normalized_cookie_path):
        return False
    return normalized_cookie_path.endswith("/") or normalized_request_path[len(normalized_cookie_path)] == "/"
