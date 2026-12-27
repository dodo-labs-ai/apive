import { useQueries } from "@tanstack/react-query";
import { Files, Laptop, Plus } from "lucide-react";
import { useCallback, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { isReservedProjectKey, useHasMemory, useProjects, useSharedWorkspace } from "@/api";
import { useLocalSyncStatus } from "@/features/local-sync";
import { pluralize } from "@/lib/format";
import {
  ActionCard,
  ConfirmDialog,
  DataTable,
  EmptyState,
  ErrorNotice,
  FilterBar,
  GroupHeader,
  Notice,
  PageHeader,
  type DataTableGroup,
} from "@/patterns";
import { Button } from "@/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/ui/select";
import { errorMessage } from "@/lib/errors";
import { newSourcePath, PROJECTS_PATH } from "@/lib/paths";
import {
  useDeleteSource,
  useLocalSyncJobs,
  useResolvedProjects,
  useSetSortMode,
  useSourceListPreferences,
  useSources,
  useSourceTypeLabels,
} from "./api";
import { deviceUpdateOf, viewerDeviceUpdates, type DeviceUpdate } from "./model/deviceUpdates";
import { UNMAPPED_GROUP_KEY } from "./model/projectGrouping";
import { sourceAttentionTone } from "./model/sourceAttention";
import type { SourceListSortMode } from "./model/sourceListOrganization";
import { isLocalAgentBackedSource, sourceExecutor } from "./model/localAgentSources";
import type { LocalDaemonReadiness } from "./model/sourceReadiness";
import {
  buildSourceRowGroups,
  sourcesNeedingAttention,
  type SourceFilter,
  type SourceRow,
} from "./model/sourceRows";
import type { ProcessAgainWay, Source } from "./model/types";
import { sourceColumns } from "./sourceColumns";
import { SourceTableContext } from "./sourceTableContext";
import { DeviceUpdateDialog } from "./DeviceUpdateDialog";
import { ProcessAgainDialog } from "./ProcessAgainDialog";
import { SourceAccessChangeDialog } from "./SourceAccessChangeDialog";
import { SourceDetailDrawer } from "./SourceDetailDrawer";
import { useSourceActions } from "./useSourceActions";
import { teamsAuthConfirmedKey, teamsRegion, type ConfirmedTeamsAuthByDevice } from "./useTeamsSignIn";

const SORT_LABELS: Record<SourceListSortMode, string> = {
  newest: "Newest first",
  name: "Name",
  recently_synced: "Recently synced",
};
const DEFAULT_SORT: SourceListSortMode = "newest";
/** "Needs you" cards shown above the table before the rest collapse into the filter. */
const ATTENTION_CARD_LIMIT = 3;

export function SourcesPage() {
  const sourcesQuery = useSources();
  const { jobs } = useLocalSyncJobs();
  const projectsQuery = useProjects();
  const preferences = useSourceListPreferences();
  const setSortMode = useSetSortMode();
  const deleteSource = useDeleteSource();
  // Document sources report their own execution device in the source list.
  const needsDaemonStatus = sourcesQuery.sources.some(
    (source) => source.status !== "paused" && isLocalAgentBackedSource(source) && sourceExecutor(source) !== "device"
      && source.ownership.viewer_is_execution_owner,
  );
  const daemonQuery = useLocalSyncStatus(needsDaemonStatus);
  const typeLabels = useSourceTypeLabels();
  const resolvedBySource = useResolvedProjects(sourcesQuery.sources);
  const sharedWorkspace = useSharedWorkspace();
  // Memory counts and wording show once the server says it has the Memory module.
  const hasMemory = useHasMemory() === true;

  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<SourceFilter>("all");
  const [openRowKey, setOpenRowKey] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<Source | null>(null);
  const [pendingProcessAgain, setPendingProcessAgain] = useState<{
    source: Source;
    ways: readonly ProcessAgainWay[];
  } | null>(null);
  const processAgain = (source: Source, ways: readonly ProcessAgainWay[]) => setPendingProcessAgain({ source, ways });
  const [pendingAccessChange, setPendingAccessChange] = useState<Source | null>(null);
  const [openUpdate, setOpenUpdate] = useState<DeviceUpdate | null>(null);
  const tableRef = useRef<HTMLDivElement>(null);

  const daemon: LocalDaemonReadiness =
    !daemonQuery.isSuccess ? "checking" : daemonQuery.data.status === "online" ? "ready" : "unavailable";
  const teamsRegions = Array.from(
    new Set(
      sourcesQuery.sources
        .filter((source) => source.type === "teams" && source.ownership.viewer_is_execution_owner)
        .map((source) => teamsRegion(source.config)),
    ),
  );
  const confirmedTeamsQueries = useQueries({
    queries: teamsRegions.map((region) => ({
      queryKey: teamsAuthConfirmedKey(region),
      queryFn: () => null as ConfirmedTeamsAuthByDevice | null,
      enabled: false,
      staleTime: Infinity,
    })),
  });
  const teamsAuthConfirmed: Record<string, ConfirmedTeamsAuthByDevice> = {};
  teamsRegions.forEach((region, index) => {
    const confirmed = confirmedTeamsQueries[index]?.data;
    if (confirmed) teamsAuthConfirmed[region] = confirmed;
  });
  const onlineDeviceIds = daemonQuery.isSuccess
    ? new Set(daemonQuery.data.devices.filter((device) => device.status === "online").map((device) => device.device_id))
    : undefined;
  const sortMode = preferences.data?.sort_mode ?? DEFAULT_SORT;
  const projects = projectsQuery.data ?? [];

  const list = {
    sources: sourcesQuery.sources,
    projects,
    resolvedBySource,
    jobs,
    daemon,
    query: search,
    filter,
    sortMode,
    typeLabels,
    teamsAuthConfirmed,
    onlineDeviceIds,
  };
  const groups = buildSourceRowGroups(list);
  const attention = sourcesNeedingAttention(
    sourcesQuery.sources,
    jobs,
    daemon,
    undefined,
    teamsAuthConfirmed,
    onlineDeviceIds,
  );
  const pinnedCount = sourcesQuery.sources.filter((source) => source.pinned_for_me).length;
  const rows = groups.flatMap((group) => group.rows);
  // Attention cards span all sources. Keep their drawer live even when the table is filtered.
  const detailGroups = openRowKey && !rows.some((row) => row.key === openRowKey) ? allGroups() : groups;
  const openGroup = detailGroups.find((group) => group.rows.some((row) => row.key === openRowKey));
  const openRow = openGroup?.rows.find((row) => row.key === openRowKey) ?? null;

  function allGroups() {
    return buildSourceRowGroups({ ...list, query: "", filter: "all" });
  }
  function viewDetails(source: Source) {
    const matches = (row: SourceRow) => row.source.id === source.id;
    const row = rows.find(matches) ?? allGroups().flatMap((group) => group.rows).find(matches);
    if (row) setOpenRowKey(row.key);
  }
  function updateDevice(source: Source) {
    setOpenUpdate(deviceUpdateOf(source, sourcesQuery.sources));
  }
  const actions = useSourceActions({ onViewDetails: viewDetails, onUpdateDevice: updateDevice });
  const deviceUpdates = viewerDeviceUpdates(sourcesQuery.sources);
  const { refetch: refetchSources } = sourcesQuery;
  const checkDevicesAgain = useCallback(() => void refetchSources(), [refetchSources]);
  const changeUpdateOpen = useCallback((open: boolean) => {
    if (!open) setOpenUpdate(null);
  }, []);

  function showAllNeedingAttention() {
    setSearch("");
    setFilter("needs_you");
    tableRef.current?.scrollIntoView({ block: "start" });
  }

  const tableGroups: DataTableGroup<SourceRow>[] = groups.map((group) => ({
    id: group.key,
    header: (
      <GroupHeader
        title={group.title}
        description={group.description}
        meta={
          hasMemory
            ? `${pluralize(group.rows.length, "source")}, ${pluralize(group.memoryCount, "memory", "memories")}`
            : pluralize(group.rows.length, "source")
        }
      />
    ),
    rows: group.rows,
  }));

  const noSources = !sourcesQuery.isPending && sourcesQuery.sources.length === 0;

  return (
    <div className="space-y-6">
      <PageHeader
        title="Sources"
        description={
          hasMemory
            ? "Sources are the places Apive reads from, such as wikis, issue trackers, chat and repositories. Each sync turns new and changed content into memories your agents can search."
            : "Sources are the places Apive reads from, such as wikis, issue trackers, chat and repositories. Each sync indexes new and changed content for your agents to search."
        }
        actions={
          <>
            {!hasMemory ? (
              <Button variant="outline" nativeButton={false} render={<Link to={PROJECTS_PATH} />}>
                Manage projects
              </Button>
            ) : null}
            <Button nativeButton={false} render={<Link to={newSourcePath()} />}>
              <Plus />
              Add source
            </Button>
          </>
        }
      />

      {sourcesQuery.isError ? (
        <ErrorNotice
          title="Could not load sources"
          message={errorMessage(sourcesQuery.error)}
          onRetry={() => void sourcesQuery.refetch()}
        />
      ) : needsDaemonStatus && daemonQuery.isError ? (
        <ErrorNotice
          title="Could not check local sync"
          message="Try again to check whether your computer is connected."
          onRetry={() => void daemonQuery.refetch()}
        />
      ) : null}

      {deviceUpdates.map((update) => (
        <Notice
          key={update.deviceId}
          tone="warn"
          icon={Laptop}
          action={
            <Button size="sm" variant="outline" onClick={() => setOpenUpdate(update)}>
              Update
            </Button>
          }
        >
          Apive on <span className="font-semibold">{update.deviceName}</span> needs an update to sync{" "}
          {pluralize(update.sources.length, "source")}.
        </Notice>
      ))}

      {attention.length > 0 ? (
        <section aria-label="Needs you" className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-foreground">
              Needs you <span className="font-normal text-muted-foreground">{attention.length}</span>
            </h2>
            {attention.length > ATTENTION_CARD_LIMIT ? (
              <Button size="sm" variant="ghost" onClick={showAllNeedingAttention}>
                View all {attention.length}
              </Button>
            ) : null}
          </div>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {attention.slice(0, ATTENTION_CARD_LIMIT).map(({ source, attention: item }) => (
              <ActionCard
                key={source.id}
                tone={sourceAttentionTone(item.reason)}
                title={source.name}
                description={item.title}
                action={
                  item.action === null ? undefined : (
                    <Button size="sm" variant="outline" disabled={!actions.attentionControl(item.action, source, item.actionLabel).enabled} onClick={() => actions.runAttention(item, source)}>
                      {actions.attentionControl(item.action, source, item.actionLabel).label}
                    </Button>
                  )
                }
              />
            ))}
          </div>
        </section>
      ) : null}

      {noSources ? (
        <EmptyState
          icon={Files}
          title="No sources yet"
          description={
            hasMemory
              ? "Add a wiki, issue tracker, repository or folder, and Apive will turn its content into memories."
              : "Add a wiki, issue tracker, repository or folder, and Apive will index its content for search."
          }
        />
      ) : (
        <div ref={tableRef} className="scroll-mt-6 space-y-3">
          <FilterBar
            search={search}
            onSearchChange={setSearch}
            searchPlaceholder={projects.some((project) => !isReservedProjectKey(project.key)) ? "Search sources or projects" : "Search sources"}
            filters={[
              { value: "all", label: "All", count: sourcesQuery.sources.length },
              { value: "needs_you", label: "Needs you", count: attention.length },
              { value: "pinned", label: "Pinned", count: pinnedCount },
            ]}
            filter={filter}
            onFilterChange={setFilter}
            trailing={
              <Select
                value={sortMode}
                onValueChange={(value) => {
                  if (value) setSortMode.mutate(value as SourceListSortMode);
                }}
              >
                <SelectTrigger size="sm" aria-label="Sort sources" className="w-44">
                  <SelectValue>{(value: SourceListSortMode) => SORT_LABELS[value]}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {(Object.keys(SORT_LABELS) as SourceListSortMode[]).map((mode) => (
                    <SelectItem key={mode} value={mode}>
                      {SORT_LABELS[mode]}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            }
          />
          <SourceTableContext.Provider
            value={{
              typeLabels,
              actions,
              onViewDetails: viewDetails,
              onDelete: setPendingDelete,
              onProcessAgain: processAgain,
              onChangeAccess: setPendingAccessChange,
            }}
          >
            <DataTable
              aria-label="Sources"
              columns={sourceColumns(sharedWorkspace, hasMemory)}
              data={groups.length === 1 && groups[0]?.key === UNMAPPED_GROUP_KEY ? rows : tableGroups}
              getRowId={(row) => row.key}
              onRowClick={(row) => setOpenRowKey(row.key)}
              selectedRowId={openRowKey}
              rowClassName={(row) => (row.source.status === "paused" ? "opacity-70" : undefined)}
              loading={sourcesQuery.isPending}
              empty={<EmptyState title="No sources match" description="Try another search or filter." />}
            />
          </SourceTableContext.Provider>
        </div>
      )}

      <SourceDetailDrawer
        row={openRow}
        typeLabel={openRow ? (typeLabels[openRow.source.type] ?? openRow.source.type) : ""}
        projectName={openGroup?.key === UNMAPPED_GROUP_KEY ? undefined : openGroup?.title}
        actions={actions}
        onChangeAccess={setPendingAccessChange}
        onProcessAgain={processAgain}
        onOpenChange={(open) => {
          if (!open) setOpenRowKey(null);
        }}
      />

      <ConfirmDialog
        open={pendingDelete !== null}
        onOpenChange={(open) => {
          if (!open) setPendingDelete(null);
        }}
        title={`Delete ${pendingDelete?.name ?? "source"}?`}
        description={
          pendingDelete
            ? `This removes the source and the ${pluralize(pendingDelete.doc_count, "item")} it synced.${
                hasMemory && pendingDelete.memory_count > 0
                  ? ` Of its ${pluralize(pendingDelete.memory_count, "memory", "memories")}, those no other source supports are retired and stop appearing in searches.`
                  : ""
              }`
            : null
        }
        confirmLabel="Delete source"
        tone="danger"
        onConfirm={() => deleteSource.mutateAsync(pendingDelete!.id)}
      />

      <ProcessAgainDialog
        source={pendingProcessAgain?.source ?? null}
        ways={pendingProcessAgain?.ways ?? []}
        onOpenChange={(open) => {
          if (!open) setPendingProcessAgain(null);
        }}
      />

      <SourceAccessChangeDialog
        source={pendingAccessChange}
        onOpenChange={(open) => {
          if (!open) setPendingAccessChange(null);
        }}
      />

      <DeviceUpdateDialog
        update={openUpdate}
        sources={sourcesQuery.sources}
        onCheckAgain={checkDevicesAgain}
        onOpenChange={changeUpdateOpen}
      />
    </div>
  );
}
