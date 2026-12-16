"""A stored document as a reader sees it: its passages in order, with their headings.

A document is a Source Unit. Its passages come from its Observations, in the
order its source type declares their kinds, then by when each was created: a
Jira issue reads as the issue, its comments, then its changes, and a
conversation as its messages, whichever of them was edited later. ``offset``
and ``limit`` of a window count passages.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import unquote, urljoin, urlsplit

from apive.genes.toolkit.markdown_images import markdown_image_sources
from apive.source_structure.source_passages import count_tokens
from apive.source_types import SourceTypeDescriptor, source_type_descriptor
from apive.sources.time import parse_source_time
from apive.storage.adapters.protocols import DocumentAttachment, DocumentPassage

__all__ = [
    "DEFAULT_DOCUMENT_PASSAGES",
    "MAX_DOCUMENT_PASSAGES",
    "MAX_DOCUMENT_TOKENS",
    "DocumentWindow",
    "document_order",
    "document_window",
    "named_attachments",
    "reader_headings",
]

DEFAULT_DOCUMENT_PASSAGES = 40
"""Passages in a window by default: most documents whole, at about 400 tokens a passage."""

MAX_DOCUMENT_PASSAGES = 200

MAX_DOCUMENT_TOKENS = 16_000
"""The most a window holds whatever its limit: what an agent takes in from one call.

A window of the default limit and average passages fits. One passage is always
shown, however long.
"""


@dataclass(frozen=True, slots=True)
class DocumentWindow:
    """Consecutive passages of one document as plain text.

    ``next_offset`` is where the document goes on, and ``None`` at its end.
    """

    text: str
    next_offset: int | None


@dataclass(frozen=True, slots=True)
class _ReaderPath:
    """A heading path as a reader takes it: the record's creation time, its author's heading, and the headings."""

    created: datetime | None
    author: str | None
    headings: tuple[str, ...]


def _instant(value: str | None) -> datetime | None:
    """A stored source time, or ``None`` when it names no instant; what is stored is still readable."""

    try:
        return parse_source_time(value)
    except ValueError:
        return None


def _author_name(value: str) -> str:
    """The author's name; an older record holds the provider's whole author object."""

    if not value.startswith("{"):
        return value
    try:
        return str(json.loads(value).get("displayName") or "").strip()
    except ValueError:
        return ""


def _authored_kinds(descriptor: SourceTypeDescriptor | None) -> frozenset[str]:
    """The Observation types whose records have an author: comments, changes and messages."""

    if descriptor is None:
        return frozenset()
    schemas = {
        kind: descriptor.record_schemas.get((profile.schema_name, profile.schema_version))
        for kind, profile in descriptor.evidence_profiles.items()
    }
    return frozenset(
        kind
        for kind, schema in schemas.items()
        if schema is not None and any(label in descriptor.author_headings for _pointer, label in schema.framing_fields)
    )


def _reader_path(source_type: str, title: str, heading_path: Sequence[str]) -> _ReaderPath:
    descriptor = source_type_descriptor(source_type)
    if descriptor is None or not descriptor.record_schemas:
        return _ReaderPath(None, None, tuple(heading_path))
    labels = {
        label
        for schema in descriptor.record_schemas.values()
        for label in (
            *(label for _pointer, label in schema.framing_fields),
            *(field.label for field in schema.fields if field.contextual and field.label),
        )
    }
    headings = list(heading_path)
    author: str | None = None
    created: datetime | None = None
    while headings:
        label, separator, value = headings[0].partition(": ")
        value = value.strip()
        if separator and label in labels:
            if label in descriptor.author_headings:
                name = _author_name(value)
                author = descriptor.author_headings[label].format(name) if name else author
            elif label in descriptor.created_labels:
                created = _instant(value)
        elif " ".join(headings[0].split()) != title:
            break
        headings.pop(0)
    return _ReaderPath(created, author, tuple(headings))


def reader_headings(source_type: str, title: str, heading_path: Sequence[str]) -> tuple[str, ...]:
    """The headings of ``heading_path`` a reader sees above a passage, outermost first.

    A record's heading path starts with its framing fields, such as its ids
    and times, which are no headings. Its author is kept, as the heading its
    source type declares.
    """

    path = _reader_path(source_type, title, heading_path)
    return (path.author, *path.headings) if path.author else path.headings


def document_order(source_type: str, passages: Sequence[DocumentPassage]) -> list[DocumentPassage]:
    """``passages`` of one document in reading order."""

    descriptor = source_type_descriptor(source_type)
    kinds = list(descriptor.evidence_profiles) if descriptor is not None else []

    def position(passage: DocumentPassage) -> tuple[int, float, str, str, int]:
        kind = passage.observation_type
        created = _reader_path(source_type, "", passage.record.heading_path).created
        instant = created or _instant(passage.record.document_time)
        return (
            kinds.index(kind) if kind in kinds else len(kinds),
            instant.timestamp() if instant is not None else 0.0,
            passage.provider_key,
            passage.record.observation_id,
            passage.record.ordinal,
        )

    return sorted(passages, key=position)


def document_window(
    source_type: str,
    title: str,
    passages: Sequence[DocumentPassage],
    *,
    offset: int | None = None,
    limit: int = DEFAULT_DOCUMENT_PASSAGES,
    around: str | None = None,
) -> DocumentWindow:
    """Up to ``limit`` passages of one document from ``offset``, within ``MAX_DOCUMENT_TOKENS``.

    Without an offset the window starts at the document's start, or, with
    ``around``, holds that passage in its middle as far as the document's ends
    allow.
    """

    ordered = document_order(source_type, passages)
    sizes: dict[int, int] = {}

    def size(index: int) -> int:
        if index not in sizes:
            sizes[index] = count_tokens(ordered[index].record.body)
        return sizes[index]

    if offset is None:
        offset = 0
        if around is not None:
            index = next((i for i, passage in enumerate(ordered) if passage.record.id == around), 0)
            offset = max(0, min(index - limit // 2, len(ordered) - limit))
            # What precedes the passage takes at most half of the window, and leaves room for the passage.
            room = min(MAX_DOCUMENT_TOKENS // 2, MAX_DOCUMENT_TOKENS - size(index)) if ordered else 0
            before = sum(size(i) for i in range(offset, index))
            while offset < index and before > room:
                before -= size(offset)
                offset += 1
    end, tokens = offset, 0
    while end < min(offset + limit, len(ordered)):
        tokens += size(end)
        if end > offset and tokens > MAX_DOCUMENT_TOKENS:
            break
        end += 1
    return DocumentWindow(
        text=_window_text(source_type, title, ordered[offset:end]),
        next_offset=end if end < len(ordered) else None,
    )


def _window_text(source_type: str, title: str, passages: Sequence[DocumentPassage]) -> str:
    """The passages under their headings; each comment, change or message starts under its own, with its time."""

    authored = _authored_kinds(source_type_descriptor(source_type))
    blocks: list[str] = []
    shown: tuple[str, ...] = ()
    observation: str | None = None
    for passage in passages:
        path = _reader_path(source_type, title, passage.record.heading_path)
        headings = path.headings
        starts = passage.record.observation_id != observation
        kind = passage.observation_type.replace("_", " ").capitalize()
        if passage.observation_type in authored:
            headings = (path.author or kind, *headings)
        elif not headings and starts and shown:
            # Without a heading of its own it would read as part of what precedes it.
            headings = (kind,)
        if path.created is not None and headings:
            created = path.created.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            headings = (f"{headings[0]} ({created})", *headings[1:])
        if starts:
            shown = ()
        observation = passage.record.observation_id
        common = 0
        while common < min(len(shown), len(headings)) and shown[common] == headings[common]:
            common += 1
        blocks.extend(f"{'#' * min(level + 1, 6)} {headings[level]}" for level in range(common, len(headings)))
        blocks.append(passage.record.body.strip("\n"))
        shown = headings
    return "\n\n".join(blocks)


# A link's destination, with one level of parentheses inside it, as a file name such as "plan (1).png" has.
_RE_LINK_DESTINATION = re.compile(r"\]\(((?:[^()\n]|\([^()\n]*\))*)\)")
_RE_ATTACHMENT_NAME = re.compile(r"\[attachment: ([^\]\n]+)\]")
_RE_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def named_attachments(
    text: str, attachments: Sequence[DocumentAttachment], *, document_url: str | None = None
) -> tuple[DocumentAttachment, ...]:
    """The attachments of a document that ``text`` names, in the document's own order, which is by name.

    Canonical Markdown names a stored file by the address of an image or link,
    or as ``[attachment: name]``; author Markdown also shows an image by
    reference or as an HTML ``<img>``, which are found as a connector finds
    them when it fetches the images. An address names the attachment whose key
    it holds: an attachment id, a file key, a repository path, or the web
    address itself, to which a relative one is resolved from ``document_url``.
    An address without a scheme or root, such as ``plan.png`` or
    ``../img/plan.png``, also names an attachment by its file name; among
    several of that name it names the one whose key ends most like the address.
    """
    if not attachments:
        return ()
    named = {attachment.revision_id for attachment in attachments if attachment.name in _labelled(text)}
    for address in _addresses(text):
        by_key = _by_web_address(address, attachments, document_url) or [
            attachment for attachment in attachments if _holds(address, unquote(attachment.key))
        ]
        named.update(attachment.revision_id for attachment in by_key or _by_name(address, attachments))
    return tuple(attachment for attachment in attachments if attachment.revision_id in named)


def _labelled(text: str) -> set[str]:
    return {name.strip() for name in _RE_ATTACHMENT_NAME.findall(text)}


def _addresses(text: str) -> list[str]:
    """Each address a link or image in ``text`` points to, once, percent-decoded, without its title."""
    links = (
        destination.strip().split(' "', 1)[0].strip("<>") for destination in _RE_LINK_DESTINATION.findall(text)
    )
    return list(dict.fromkeys(unquote(address) for address in (*links, *markdown_image_sources(text))))


def _by_web_address(
    address: str, attachments: Sequence[DocumentAttachment], document_url: str | None
) -> list[DocumentAttachment]:
    """The attachments keyed by the web address that ``address`` is, read from the document's own."""
    wanted = _web_address(urljoin(document_url or "", address))
    return [attachment for attachment in attachments if wanted and _web_address(unquote(attachment.key)) == wanted]


def _web_address(url: str) -> str | None:
    """``url`` with its scheme and host in lower case, which name the same site in any case; ``None`` for another text."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None
    return parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower()).geturl()


def _paths(address: str) -> tuple[str, str]:
    """The path ``address`` is, read whole, as a file name may hold ``?`` or ``#``, and without its query and fragment."""
    return address, address.split("?", 1)[0].split("#", 1)[0]


def _holds(address: str, key: str) -> bool:
    """Whether ``address`` holds ``key`` as a whole run: at its start or after a separator, to its end or a separator.

    A key of one path segment is too short to tell apart by that alone. An id
    of digits is held only as a whole segment, so it is not found in a port, a
    query or another id; a file name is held only by an address without a
    scheme, so a file elsewhere of the same name is not taken for it.
    """
    if "/" not in key:
        if not key or (not key.isdigit() and _RE_SCHEME.match(address)):
            return False
        whole, path = _paths(address)
        return key in path.split("/") or (not key.isdigit() and key in whole.split("/"))
    start = address.find(key)
    while start != -1:
        end = start + len(key)
        if (start == 0 or not address[start - 1].isalnum()) and (end == len(address) or not address[end].isalnum()):
            return True
        start = address.find(key, start + 1)
    return False


def _by_name(address: str, attachments: Sequence[DocumentAttachment]) -> list[DocumentAttachment]:
    """The attachments a relative ``address`` names by file name, narrowed to the keys that end most like it."""
    if _RE_SCHEME.match(address) or address.startswith("/"):
        return []
    for path in _paths(address):
        segments = [segment for segment in path.split("/") if segment not in {"", ".", ".."}]
        same_name = [attachment for attachment in attachments if segments and attachment.name == segments[-1]]
        if same_name:
            break

    def shared(attachment: DocumentAttachment) -> int:
        key = attachment.key.split("/")
        return next(
            (count for count in range(min(len(key), len(segments)), 0, -1) if key[-count:] == segments[-count:]), 0
        )

    best = max((shared(attachment) for attachment in same_name), default=0)
    return [attachment for attachment in same_name if shared(attachment) == best]
