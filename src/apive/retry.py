"""Provider, acquisition and storage retry policy, shared with the slim collector."""

from __future__ import annotations

import sys
from typing import Protocol

import httpx

RETRYABLE_STATUS_CODES = frozenset({408, 409, 429})


def _matches(error: BaseException, module: str, name: str) -> bool:
    """Check an optional provider's exception type without loading its SDK."""
    exception_type = getattr(sys.modules.get(module), name, None)
    return isinstance(exception_type, type) and isinstance(error, exception_type)


def provider_status_code(exc: BaseException) -> int | None:
    """Return the HTTP status the provider answered with, when it answered.

    On some routes LiteLLM reports any provider answer as a connection error
    with a status of its own. The answer's status is then the one on the HTTP
    error underneath, so a rejected request is not mistaken for a server fault.
    A provider client that raises httpx's own status error carries the status
    on its response.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    if _matches(exc, "litellm", "APIConnectionError"):
        answered = _answered_status_code(exc)
        if answered is not None:
            return answered
    raw = getattr(exc, "status_code", None)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def is_retryable_provider_error(exc: BaseException) -> bool:
    """Whether a failed provider request may succeed when sent again unchanged.

    Timeouts, connection failures, request timeout (408), conflict (409), rate
    limiting (429) and server errors (5xx) are transient, whether LiteLLM or
    an httpx client reports them. Every other failure repeats for the same
    request.
    """
    if isinstance(
        exc,
        (TimeoutError, ConnectionError, httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError),
    ):
        return True
    status_code = provider_status_code(exc)
    return status_code is not None and is_retryable_status(status_code)


def is_retryable_status(status_code: int) -> bool:
    """Whether a provider answer with ``status_code`` may differ when the request is sent again.

    Request timeout (408), conflict (409), rate limiting (429) and server
    errors (5xx) may. Any other status, a rejected request, credential or
    model among them, is the answer the same request gets again.
    """
    return status_code in RETRYABLE_STATUS_CODES or status_code >= 500


def is_connection_failure(exc: BaseException) -> bool:
    """Whether the request never reached the provider, anywhere in the error's chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, (ConnectionError, httpx.ConnectError, httpx.ConnectTimeout)):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _answered_status_code(exc: BaseException) -> int | None:
    seen: set[int] = set()
    current: BaseException | None = exc.__cause__ or exc.__context__
    while current is not None and id(current) not in seen:
        if isinstance(current, httpx.HTTPStatusError):
            return current.response.status_code
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def terminal_failure_retryable(terminal_category: str, status_code: int | None) -> bool:
    """Whether a model call that ended in ``terminal_category`` may succeed when it is made again.

    A call that overran its deadline may. A provider error may when the
    provider never answered, through a timeout or a connection failure, or
    answered with a transient status: 408, 409, 429 or 5xx. A provider that
    refused the request, its credential or its model, as with 400, 401, 403,
    404 or 422, refuses it again. Every other category fails the same way
    again.
    """
    if terminal_category == "deadline_exceeded":
        return True
    return terminal_category == "provider_error" and (status_code is None or is_retryable_status(status_code))


class TransientErrorClassifier(Protocol):
    """A store that names which of its own driver errors may succeed when the work runs again.

    Each store adapter owns this classification for the driver it binds: a lock
    or busy timeout, a lost connection or a 5xx from an object store is
    transient; a constraint violation, a missing table or a malformed statement
    is not.
    """

    def is_transient_error(self, error: BaseException) -> bool: ...


def failure_retryable(error: BaseException, *, store: TransientErrorClassifier | None = None) -> bool:
    """Whether a failed Source Unit derivation, lifecycle or sync run may succeed when it runs again.

    A failure is retryable only when its cause proves it transient:

    - an exception that declares itself retryable through its ``retryable``
      attribute, such as the loss of the Source activity fence;
    - a failed model call that ``terminal_failure_retryable`` accepts: a
      deadline overrun, or a provider error the provider never answered or
      answered with 408, 409, 429 or 5xx;
    - an embedding call that overran its deadline or never reached the
      provider, or a raw provider error that ``is_retryable_provider_error``
      accepts, such as a Gene's httpx timeout, connection failure, 429 or 5xx;
    - a storage error that ``store`` classifies as transient (a store that
      names no transient errors classifies none).

    An exception that says none of this, raised ``from`` a cause, is as
    retryable as that cause: a Gene that words a provider error as its own
    ``RuntimeError`` keeps the error's answer. Only the explicit cause counts;
    an exception raised while another was being handled is not caused by it.
    An exception that declares ``retryable`` answers for its whole chain.

    Every other failure fails the same way again: a provider that refused the
    request, its credential or its model (400, 401, 403, 404, 422), a request
    error, an invalid model response, and any exception that declares nothing. Such a failure is
    not retried within the run and the revision stays uncommitted; recovery of a
    staged derivation ends that derivation and continues with the next. The Unit
    is derived again when a later run projects it again: the provider changes
    the Document and an incremental sync picks it up, or an operator reprocesses
    it.
    """

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        declared = getattr(current, "retryable", None)
        if declared is not None:
            return bool(declared)
        category = getattr(current, "terminal_category", None)
        if category is not None:
            return terminal_failure_retryable(category, provider_status_code(current))
        if _proves_transient(current, store):
            return True
        current = current.__cause__
    return False


def _proves_transient(error: BaseException, store: TransientErrorClassifier | None) -> bool:
    """Whether ``error`` itself is a transient embedding, provider or storage failure."""

    if _matches(error, "apive.llm.embedding", "EmbeddingDeadlineExceeded"):
        return True
    if _matches(error, "apive.llm.embedding", "EmbeddingProviderError") and getattr(error, "unreachable", False):
        return True
    if is_retryable_provider_error(error):
        return True
    classify = getattr(store, "is_transient_error", None)
    return classify is not None and bool(classify(error))
