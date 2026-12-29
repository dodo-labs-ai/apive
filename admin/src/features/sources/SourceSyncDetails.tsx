import { RefreshCw } from "lucide-react";
import { formatCount } from "@/lib/format";
import { DrawerSection, Notice, StatusBadge } from "@/patterns";
import { failedItemsTitle, retryingAfterUpgradeTitle, type SourceFailedItems } from "./model/sourceFailedItems";
import type { Source } from "./model/types";

interface SourceSyncDetailsProps {
  failures: SourceFailedItems | null;
  warnings: Source["attachment_warnings"];
}

/** A page can be readable while one of its files is missing. Keep those pages out of the failure count. */
export function SourceSyncDetails({ failures: failedItems, warnings }: SourceSyncDetailsProps) {
  return (
    <>
      {failedItems ? (
        <DrawerSection title={failedItemsTitle(failedItems.count)}>
          {failedItems.retryingAfterUpgrade > 0 ? (
            <Notice tone="live" icon={RefreshCw} title={retryingAfterUpgradeTitle(failedItems.retryingAfterUpgrade)}>
              Apive was upgraded. The sync on its way retries each item that failed before the upgrade once with the
              new version.
            </Notice>
          ) : null}
          <p className="text-sm text-muted-foreground">
            Syncing this source retries every failed item. If a reason points to access or sign-in, fix that first,
            then sync.
          </p>
          <ul className="divide-y rounded-lg border">
            {failedItems.items.map((item) => (
              <li key={item.documentId} className="space-y-0.5 p-3">
                <div className="flex items-center gap-2">
                  <p className="min-w-0 flex-1 break-words font-medium text-foreground">{item.title}</p>
                  {item.retryingAfterUpgrade ? <StatusBadge tone="live">Retrying</StatusBadge> : null}
                </div>
                <p className="break-words text-xs text-muted-foreground">
                  {item.stage ? <span className="font-medium text-subtle-foreground">{item.stage}: </span> : null}
                  {item.reason}
                </p>
              </li>
            ))}
          </ul>
          {failedItems.count > failedItems.items.length ? (
            <p className="break-words text-xs text-muted-foreground">
              Showing the {formatCount(failedItems.items.length)} most recent of {formatCount(failedItems.count)} failed
              items.
            </p>
          ) : null}
        </DrawerSection>
      ) : null}
      {warnings?.count ? (
        <DrawerSection title="Pages with missing attachments">
          <ul className="divide-y rounded-lg border">
            {warnings.items.map((item) => (
              <li key={item.document_id} className="space-y-1 break-words p-3">
                <p className="text-sm font-medium">{item.title || item.document_id}</p>
                <p className="text-sm">{item.message}</p>
              </li>
            ))}
          </ul>
          {warnings.count > warnings.items.length ? (
            <p className="text-xs text-muted-foreground">
              Showing {formatCount(warnings.items.length)} of {formatCount(warnings.count)} pages.
            </p>
          ) : null}
        </DrawerSection>
      ) : null}
    </>
  );
}
