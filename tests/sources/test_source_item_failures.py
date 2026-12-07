"""The failure ledger owns the retry of each failed Document, once per release."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from apive.release import current_release
from apive.sources.item_failures import FailedItemRetry, RunItemFailure, SourceItemFailure, with_inherited_rename
from tests.genes.test_stored_input_currency import (
    SOURCE_ID,
    SPRINT_HISTORY,
    SYNCED_AT,
    JiraProvider,
    authored,
    doc_id,
)
SCHEDULED = FailedItemRetry.RETRYABLE




def _change(harness, issue_key: str) -> str:
    """A new changelog entry on the issue, which an incremental discovery returns; returns the entry's id."""
    histories = harness.provider.histories[issue_key]
    entry_id = str(9100 + len(histories))
    histories.append(authored({**SPRINT_HISTORY, "id": entry_id}, "Ann"))
    harness.provider.changed.add(issue_key)
    harness.provider.modified[issue_key] = SYNCED_AT + timedelta(minutes=len(histories))
    return entry_id












def test_a_ledger_row_keeps_the_rename_an_earlier_item_attested():
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    renamed = JiraProvider()._item("PAY-1")
    renamed.renamed_from = "PAY:old-unit"
    fresh = JiraProvider()._item("PAY-1")
    first = SourceItemFailure.recorded(
        None,
        RunItemFailure(
            document_id=doc_id("PAY-1"), stage="fetch", error_class="builtins.ValueError", message="failed",
            retryable=False, item=renamed,
        ),
        source_id=SOURCE_ID, release=current_release(), failed_at=now,
    )

    again = SourceItemFailure.recorded(
        first,
        RunItemFailure(
            document_id=doc_id("PAY-1"), stage="fetch", error_class="builtins.ValueError", message="failed",
            retryable=False, item=fresh,
        ),
        source_id=SOURCE_ID, release=current_release(), failed_at=now,
    )

    assert again.item is not None and again.item.renamed_from == "PAY:old-unit"
    assert fresh.renamed_from is None
    assert with_inherited_rename(fresh, first).renamed_from == "PAY:old-unit"
    assert with_inherited_rename(fresh, None) is fresh


