import { MoreHorizontal } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { useHasMemory, useSharedWorkspace } from "@/api";
import { sourceEvaluationPath, sourceSettingsPath } from "@/lib/paths";
import { Button } from "@/ui/button";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/ui/dropdown-menu";
import { canChangeSourceAccess } from "./model/sourceAccess";
import type { SourceRow } from "./model/sourceRows";
import type { ProcessAgainWay, Source } from "./model/types";
import type { SourceActions } from "./useSourceActions";

interface SourceRowActionsProps {
  row: SourceRow;
  actions: SourceActions;
  onViewDetails: (source: Source) => void;
  onDelete: (source: Source) => void;
  onProcessAgain: (source: Source, ways: readonly ProcessAgainWay[]) => void;
  onChangeAccess: (source: Source) => void;
}

/** The menu item that opens Process again, in the row and the drawer menus. */
export function ProcessAgainMenuItem({ ways, onClick }: { ways: readonly ProcessAgainWay[]; onClick: () => void }) {
  return (
    <DropdownMenuItem disabled={ways.length === 0} onClick={onClick}>
      Process again…
    </DropdownMenuItem>
  );
}

/**
 * One primary button (the fix when the source needs the user, else its sync) and a menu of the rest.
 *
 * The menu names its groups: what the source is (details and configuration),
 * its syncs, what it does for the viewer, and how it is managed, with Delete
 * last. An action the row's button already runs is left out of the menu.
 */
export function SourceRowActions({
  row,
  actions,
  onViewDetails,
  onDelete,
  onProcessAgain,
  onChangeAccess,
}: SourceRowActionsProps) {
  const navigate = useNavigate();
  const sharedWorkspace = useSharedWorkspace();
  // Pipeline checks open the Evaluation page, which only a server with the Memory module has.
  const hasMemory = useHasMemory() === true;
  const { source, attention, activity } = row;
  const capabilities = source.capabilities;
  const sync = actions.syncControl(source, activity);
  const canSync = Boolean(capabilities?.can_sync) && source.status === "active";
  const canStop = actions.canStopSync(source, activity);
  const syncIsLive = activity !== undefined && ["queued", "active", "recovering"].includes(activity.state);
  // While a sync runs, the row's button stops it, unless the button carries the source's fix; a queued sync keeps its own button.
  const stopIsPrimary = !attention && canStop && (activity?.state === "active" || activity?.state === "recovering");
  const control = attention?.action ? actions.attentionControl(attention.action, source, attention.actionLabel) : null;
  const buttonSyncs = attention
    ? attention.action === "sync_now" || attention.action === "retry"
    : !stopIsPrimary && canSync;
  const processAgain = actions.processAgainControl(source, activity);

  return (
    <div className="flex items-center justify-end gap-1" onClick={(event) => event.stopPropagation()}>
      {attention ? (
        attention.action === null ? null : (
          <Button size="sm" variant="outline" disabled={!control?.enabled} onClick={() => actions.runAttention(attention, source)}>
            {control?.label}
          </Button>
        )
      ) : stopIsPrimary ? (
        <Button size="sm" variant="outline" onClick={() => actions.stopSync(source)}>
          Stop sync
        </Button>
      ) : canSync ? (
        <Button size="sm" variant="outline" disabled={!sync.enabled} onClick={() => actions.syncNow(source, sync.retryTarget)}>
          {sync.label}
        </Button>
      ) : null}
      <DropdownMenu>
        <DropdownMenuTrigger render={<Button size="icon-sm" variant="ghost" aria-label={`More actions for ${source.name}`} />}>
          <MoreHorizontal />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-60">
          <DropdownMenuItem onClick={() => onViewDetails(source)}>View details</DropdownMenuItem>
          {attention?.action !== "configure" ? (
            <DropdownMenuItem disabled={!capabilities?.can_configure} onClick={() => navigate(sourceSettingsPath(source.id))}>
              Configure
            </DropdownMenuItem>
          ) : null}
          <DropdownMenuSeparator />
          <DropdownMenuGroup>
            <DropdownMenuLabel>Sync</DropdownMenuLabel>
            {buttonSyncs ? null : (
              <DropdownMenuItem disabled={!canSync || !sync.enabled} onClick={() => actions.syncNow(source, sync.retryTarget)}>
                {sync.label}
              </DropdownMenuItem>
            )}
            {processAgain.visible ? (
              <ProcessAgainMenuItem ways={processAgain.ways} onClick={() => onProcessAgain(source, processAgain.ways)} />
            ) : null}
            {canStop && !stopIsPrimary ? (
              <DropdownMenuItem onClick={() => actions.stopSync(source)}>Stop sync</DropdownMenuItem>
            ) : null}
            <DropdownMenuItem
              // Pausing stops a sync, so it stays available during one; resuming waits for a sync or an access change to end.
              disabled={
                !capabilities?.can_configure ||
                (source.status === "paused" && (syncIsLive || source.access_state === "changing"))
              }
              onClick={() => actions.togglePaused(source)}
            >
              {source.status === "paused" ? "Resume syncing" : "Pause syncing"}
            </DropdownMenuItem>
          </DropdownMenuGroup>
          <DropdownMenuSeparator />
          <DropdownMenuGroup>
            <DropdownMenuLabel>For me</DropdownMenuLabel>
            <DropdownMenuCheckboxItem
              checked={source.enabled_for_me ?? true}
              disabled={!capabilities?.can_subscribe}
              onCheckedChange={() => actions.toggleUsedInSearches(source)}
            >
              Use in my searches
            </DropdownMenuCheckboxItem>
            <DropdownMenuItem onClick={() => actions.togglePinned(source)}>
              {source.pinned_for_me ? "Unpin" : "Pin to top"}
            </DropdownMenuItem>
          </DropdownMenuGroup>
          <DropdownMenuSeparator />
          <DropdownMenuGroup>
            <DropdownMenuLabel>Manage</DropdownMenuLabel>
            {canChangeSourceAccess(source, sharedWorkspace) ? (
              <DropdownMenuItem onClick={() => onChangeAccess(source)}>Change who can use this source</DropdownMenuItem>
            ) : null}
            {hasMemory ? (
              <DropdownMenuItem onClick={() => navigate(sourceEvaluationPath(source.id))}>Pipeline checks</DropdownMenuItem>
            ) : null}
          </DropdownMenuGroup>
          <DropdownMenuSeparator />
          <DropdownMenuItem variant="destructive" disabled={!capabilities?.can_delete} onClick={() => onDelete(source)}>
            Delete source
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  );
}
