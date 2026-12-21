import { Info, MoreHorizontal, RefreshCw } from "lucide-react";
import { useHasMemory, useSharedWorkspace } from "@/api";
import { formatCount, formatDateTime, formatInterval, formatRelative, formatUntil } from "@/lib/format";
import { ActionCard, CopyableCommand, DetailDrawer, DrawerSection, Notice, PropertyList, StatusBadge } from "@/patterns";
import { Button } from "@/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/ui/dropdown-menu";
import { canChangeSourceAccess } from "./model/sourceAccess";
import { DAEMON_START_COMMAND, DAEMON_STATUS_COMMAND } from "./model/deviceCommands";
import { sourceExecutor } from "./model/localAgentSources";
import { sourceAttentionTone } from "./model/sourceAttention";
import { failedItemsTitle, retryingAfterUpgradeTitle } from "./model/sourceFailedItems";
import { presentSourceSyncActivity } from "./model/sourceSyncActivity";
import type { SourceRow } from "./model/sourceRows";
import type { ProcessAgainWay, Source } from "./model/types";
import { sourceRunsOn } from "./sourceRunsOn";
import { SourceAccessLabel, SourceAccessTransitionSection } from "./SourceAccess";
import { SourceEvaluationChip } from "./SourceEvaluationChip";
import { SourceIcon } from "./SourceIcon";
import { SourceMemoryGeneration } from "./SourceMemoryGeneration";
import { ProcessAgainMenuItem } from "./SourceRowActions";
import { SourceScopeTransitionSection } from "./SourceScopeTransitionSection";
import type { SourceActions } from "./useSourceActions";

interface SourceDetailDrawerProps {
  row: SourceRow | null;
  typeLabel: string;
  projectName: string | undefined;
  actions: SourceActions;
  onChangeAccess: (source: Source) => void;
  onProcessAgain: (source: Source, ways: readonly ProcessAgainWay[]) => void;
  onOpenChange: (open: boolean) => void;
}

export function SourceDetailDrawer({
  row,
  typeLabel,
  projectName,
  actions,
  onChangeAccess,
  onProcessAgain,
  onOpenChange,
}: SourceDetailDrawerProps) {
  const sharedWorkspace = useSharedWorkspace();
  const hasMemory = useHasMemory() === true;
  if (row === null) return <DetailDrawer open={false} onOpenChange={onOpenChange} title="" children={null} />;
  const { source, activity, attention } = row;
  const presentation = activity ? presentSourceSyncActivity(activity, source.name, "items") : null;
  const schedule = source.sync_schedule;
  const { failedItems } = row;
  const sync = actions.syncControl(source, activity);
  const canStop = actions.canStopSync(source, activity);
  const canSync = Boolean(source.capabilities?.can_sync) && source.status === "active";
  const canChangeAccess = canChangeSourceAccess(source, sharedWorkspace);
  const processAgain = actions.processAgainControl(source, activity);
  const hasMenu = canChangeAccess || processAgain.visible;

  return (
    <DetailDrawer
      open
      onOpenChange={onOpenChange}
      title={source.name}
      subtitle={typeLabel}
      leading={
        <span className="flex size-9 shrink-0 items-center justify-center rounded-md border bg-surface-subtle">
          <SourceIcon type={source.type} className="size-5" />
        </span>
      }
      actions={
        canStop || canSync || hasMenu ? (
          <>
            {canStop ? (
              <Button size="sm" variant="outline" onClick={() => actions.stopSync(source)}>
                Stop sync
              </Button>
            ) : null}
            {canSync ? (
              <Button size="sm" variant="outline" disabled={!sync.enabled} onClick={() => actions.syncNow(source, sync.retryTarget)}>
                {sync.label}
              </Button>
            ) : null}
            {hasMenu ? (
              <DropdownMenu>
                <DropdownMenuTrigger render={<Button size="icon-sm" variant="ghost" aria-label={`More actions for ${source.name}`} />}>
                  <MoreHorizontal />
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start" className="w-60">
                  {processAgain.visible ? (
                    <ProcessAgainMenuItem ways={processAgain.ways} onClick={() => onProcessAgain(source, processAgain.ways)} />
                  ) : null}
                  {canChangeAccess ? (
                    <DropdownMenuItem onClick={() => onChangeAccess(source)}>Change who can use this source</DropdownMenuItem>
                  ) : null}
                </DropdownMenuContent>
              </DropdownMenu>
            ) : null}
          </>
        ) : null
      }
    >
      <PropertyList
        layout="row"
        items={[
          { label: "Runs on", value: sourceRunsOn(row).label },
          ...(sharedWorkspace
            ? [{ label: "Access", value: <SourceAccessLabel source={source} /> }]
            : []),
          ...(projectName ? [{ label: "Project", value: projectName }] : []),
        ]}
      />

      <SourceEvaluationChip source={source} />

      {attention ? (
        <ActionCard
          tone={sourceAttentionTone(attention.reason)}
          title={attention.title}
          description={attention.detail}
          action={
            attention.action === null || attention.action === "view_details" ? null : (
              <Button size="sm" disabled={!actions.attentionControl(attention.action, source, attention.actionLabel).enabled} onClick={() => actions.runAttention(attention, source)}>
                {actions.attentionControl(attention.action, source, attention.actionLabel).label}
              </Button>
            )
          }
        />
      ) : null}

      {sharedWorkspace ? <SourceAccessTransitionSection source={source} /> : null}

      <SourceScopeTransitionSection source={source} activity={activity} />

      {source.status !== "paused" && row.readiness === "local_sync_unavailable" &&
      (sourceExecutor(source) !== "device" || source.ownership.viewer_is_execution_owner) ? (
        <DrawerSection title="Check connection">
          <p className="text-sm">
            Check local sync in a terminal on {source.execution?.device?.name ?? "your computer"}.
            Previously indexed content remains searchable.
          </p>
          <CopyableCommand command={DAEMON_STATUS_COMMAND} />
          <p className="text-sm">If the installed service is stopped, start it.</p>
          <CopyableCommand command={DAEMON_START_COMMAND} />
        </DrawerSection>
      ) : null}

      <DrawerSection title="Sync">
        <PropertyList
          items={[
            {
              label: "Status",
              value: presentation ? (
                <StatusBadge
                  tone={
                    activity?.state === "failed"
                      ? "danger"
                      : activity?.state === "success"
                        ? "ok"
                        : activity?.state === "stopped"
                          ? "idle"
                          : "live"
                  }
                >
                  {presentation.message}
                </StatusBadge>
              ) : (
                "Not synced yet"
              ),
              // The attention card above already explains a problem in full.
              hint: attention ? undefined : presentation?.detail,
            },
            ...(presentation?.failureReason
              ? [{
                  label: "Error",
                  value: <span className="break-words font-mono text-xs">{presentation.failureReason}</span>,
                }]
              : []),
            {
              label: "Last sync",
              value: source.last_sync ? formatRelative(source.last_sync) : "Never",
              hint: source.last_sync ? formatDateTime(source.last_sync) : undefined,
            },
            {
              label: "Schedule",
              value: schedule?.enabled ? formatInterval(schedule.interval_minutes) : "Manual only",
              hint:
                schedule?.enabled && schedule.next_run_at && source.status === "active"
                  ? `Next run ${formatUntil(schedule.next_run_at)}`
                  : undefined,
            },
          ]}
        />
        {presentation?.notice ? <Notice tone="idle" icon={Info}>{presentation.notice}</Notice> : null}
      </DrawerSection>

      <DrawerSection title="Content">
        <PropertyList
          layout="row"
          items={[
            { label: "Items synced", value: formatCount(source.doc_count) },
            ...(hasMemory
              ? [
                  { label: "Memories", value: formatCount(source.memory_count ?? row.memoryCount) },
                  { label: "Create memories", value: <SourceMemoryGeneration source={source} /> },
                ]
              : []),
            { label: "Used in my searches", value: source.enabled_for_me ?? true ? "Yes" : "No" },
          ]}
        />
      </DrawerSection>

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
                  <p className="min-w-0 flex-1 truncate font-medium text-foreground">{item.title}</p>
                  {item.retryingAfterUpgrade ? <StatusBadge tone="live">Retrying</StatusBadge> : null}
                </div>
                <p className="text-xs text-muted-foreground">
                  {item.stage ? <span className="font-medium text-subtle-foreground">{item.stage}: </span> : null}
                  {item.reason}
                </p>
              </li>
            ))}
          </ul>
          {failedItems.count > failedItems.items.length ? (
            <p className="text-xs text-muted-foreground">
              Showing the {formatCount(failedItems.items.length)} most recent of {formatCount(failedItems.count)} failed
              items.
            </p>
          ) : null}
        </DrawerSection>
      ) : null}
    </DetailDrawer>
  );
}
