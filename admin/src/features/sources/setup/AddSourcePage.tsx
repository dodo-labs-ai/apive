import { Link } from "react-router-dom";
import { errorMessage } from "@/lib/errors";
import { newSourcePath, SOURCES_PATH } from "@/lib/paths";
import { BackLink, ErrorNotice, PageHeader } from "@/patterns";
import { Badge } from "@/ui/badge";
import { Skeleton } from "@/ui/skeleton";
import { useSourceTypes } from "../api";
import { SourceIcon } from "../SourceIcon";
import { AgentPluginSetupSection } from "./AgentPluginSetup";
import { runBadge } from "./model/sourceTypePicker";

/**
 * `/sources/new`: the source types a person can add, each opening its setup
 * page, and the coding agents whose plugin adds Apive's tools.
 */
export function AddSourcePage() {
  const types = useSourceTypes();

  return (
    <div className="space-y-6">
      <BackLink label="Sources" render={<Link to={SOURCES_PATH} />} />
      <PageHeader title="Add source" description="Choose where Apive reads from. Each sync reads new and changed content for your agents to search." />
      {types.isError ? (
        <ErrorNotice title="Could not load source types" message={errorMessage(types.error)} onRetry={() => void types.refetch()} />
      ) : null}
      {types.isPending ? (
        <div aria-busy="true" aria-label="Loading source types" className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <Skeleton className="h-28" />
          <Skeleton className="h-28" />
          <Skeleton className="h-28" />
        </div>
      ) : (
        <ul aria-label="Source types" className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {(types.data ?? []).map((type) => (
            <li key={type.name}>
              <Link
                to={newSourcePath(type.name)}
                className="flex h-full flex-col gap-2 rounded-lg border p-4 outline-none transition-colors hover:bg-muted/50 focus-visible:ring-3 focus-visible:ring-ring/50"
              >
                <span className="flex items-center gap-2.5">
                  <SourceIcon type={type.name} className="size-5" />
                  <span className="font-medium text-foreground">{type.display_name}</span>
                </span>
                <span className="flex-1 text-sm text-muted-foreground">{type.description}</span>
                <Badge variant="outline">{runBadge(type)}</Badge>
              </Link>
            </li>
          ))}
        </ul>
      )}
      <AgentPluginSetupSection />
    </div>
  );
}
