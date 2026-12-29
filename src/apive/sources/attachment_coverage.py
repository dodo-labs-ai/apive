"""What a complete attachment listing could not resolve for a fetched Document.

The acquisition record and stored input both carry the fetched item's extra
fields. Keep provider parsing out of the pipeline and UI.
"""

from __future__ import annotations

from apive.models import ContentItem
from apive.sources.item_failures import ATTACHMENT_STAGE, RunItemFailure

_MISSING = "missing_attachments"


def record_missing_attachments(item: ContentItem, names: tuple[str, ...]) -> None:
    """Replace the previous fetch's answer, including on a retry of the same item."""
    if names:
        item.extra[_MISSING] = list(names)
    else:
        item.extra.pop(_MISSING, None)


def missing_attachments(item: ContentItem) -> tuple[str, ...]:
    if _MISSING not in item.extra:
        return ()
    names = item.extra[_MISSING]
    if not isinstance(names, list) or not names or not all(isinstance(name, str) and name.strip() for name in names):
        raise ValueError("Missing attachment names must be a non-empty list of filenames")
    return tuple(names)


def _missing_file_message(names: tuple[str, ...]) -> str:
    """Name as many files as fit in the ledger while keeping the recovery instructions."""
    labels: list[str] = []
    for name in names:
        label = " ".join(name.split())
        if len(label) > 160:
            label = label[:157] + "…"
        if sum(map(len, labels)) + len(label) + 4 * len(labels) > 300:
            break
        labels.append(f"“{label}”")
    files = ", ".join(labels)
    if len(labels) < len(names):
        files += f" and {len(names) - len(labels)} more"
    return f"The page synced, but Apive could not find {files}. Restore the missing files or fix the links, then select Sync now."


def attachment_warning(item: ContentItem, discovered: ContentItem, unit_id: str | None) -> RunItemFailure | None:
    """Retry an unresolved attachment with its Document, without failing the committed text."""
    names = missing_attachments(item)
    if not names:
        return None
    return RunItemFailure(
        document_id=item.item_id,
        source_unit_id=unit_id,
        title=item.title,
        stage=ATTACHMENT_STAGE,
        error_class="MissingAttachment",
        error_code="missing_attachment",
        message=_missing_file_message(names),
        retryable=False,
        item=discovered,
    )
