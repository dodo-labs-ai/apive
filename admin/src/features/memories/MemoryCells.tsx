import { ArrowUpRight, Link2, TextQuote } from "lucide-react";
import type { MouseEvent } from "react";
import { Link } from "react-router-dom";
import { useSharedWorkspace } from "@/api";
import { formatCount, formatRelative, pluralize } from "@/lib/format";
import { StatusBadge } from "@/patterns";
import { MemoryStatusLabel, MemoryTypeBadge, OnlyMeLabel, ProjectLabel, SourceLabel } from "./MemoryBadges";
import { useMemoryTable } from "./memoryTableContext";
import {
  sourceName,
  sourceSummary,
  type MemoryListRow,
  type MemoryRow,
  type PassageRow,
  type RelationHint,
} from "./model/memoryRows";
import { projectBadge } from "./model/projects";

/** Links inside a row open their own target instead of the row's. */
function stopRowClick(event: MouseEvent) {
  event.stopPropagation();
}

function RelationHintLink({ hint }: { hint: RelationHint }) {
  if (hint.kind === "conflicts") {
    return (
      <Link
        to={hint.target}
        onClick={stopRowClick}
        className="inline-flex items-center gap-1 text-xs font-medium text-tone-danger-foreground hover:underline"
      >
        <Link2 aria-hidden className="size-3" />
        {pluralize(hint.count, "conflict")}
      </Link>
    );
  }
  return (
    <Link
      to={hint.target}
      onClick={stopRowClick}
      className="inline-flex items-center gap-1 text-xs font-medium text-tone-live-foreground hover:underline"
    >
      <ArrowUpRight aria-hidden className="size-3" />
      Updated by a newer memory
    </Link>
  );
}

/** The row's main cell: a Memory, or a Source Passage with the Memories it holds. */
export function ItemCell({ row }: { row: MemoryListRow }) {
  return row.kind === "passage" ? <PassageCell row={row} /> : <MemoryCell row={row} />;
}

function MemoryCell({ row }: { row: MemoryRow }) {
  const { projects, typeLabels } = useMemoryTable();
  const sharedWorkspace = useSharedWorkspace();
  const project = row.context ? projectBadge(row.context.projectKey, projects) : null;
  const sources = row.context ? sourceSummary(row.context.sources) : null;
  return (
    <div className="flex min-w-0 flex-col gap-1.5 whitespace-normal">
      <Link to={row.target} onClick={stopRowClick} className="font-medium text-foreground hover:underline">
        {row.content}
      </Link>
      <div className="flex flex-wrap items-center gap-x-3.5 gap-y-1">
        {project ? <ProjectLabel project={project} /> : null}
        {sources ? (
          <span className="inline-flex min-w-0 items-center gap-1">
            <SourceLabel source={sources.first} name={sourceName(sources.first, typeLabels)} />
            {sources.more > 0 ? (
              <span className="text-xs text-muted-foreground">and {formatCount(sources.more)} more</span>
            ) : null}
          </span>
        ) : null}
        {sharedWorkspace && row.context?.isPrivate ? <OnlyMeLabel /> : null}
        {row.relationHints.map((hint) => (
          <RelationHintLink key={hint.kind} hint={hint} />
        ))}
      </div>
    </div>
  );
}

/** A Unit title's values, without the kind line that heads it. */
function titleValues(title: string): string {
  const values = title.split("\n").slice(1);
  return values.length > 0 ? values.join("\n") : title;
}

function PassageCell({ row }: { row: PassageRow }) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5 whitespace-normal">
      <div className="flex flex-col gap-0.5">
        <span className="font-medium whitespace-pre-line text-foreground">{titleValues(row.title)}</span>
        {row.headingPath.length > 0 ? (
          <span className="text-xs text-muted-foreground">{row.headingPath.join(" > ")}</span>
        ) : null}
      </div>
      <p className="line-clamp-3">{row.text}</p>
      {row.memories.length > 0 ? (
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">Memories from this passage</span>
          <ul className="flex flex-col gap-1">
            {row.memories.map((memory) => (
              <li key={memory.id}>
                <Link to={memory.target} onClick={stopRowClick} className="font-medium text-foreground hover:underline">
                  {memory.summary}
                </Link>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}

export function TypeCell({ row }: { row: MemoryListRow }) {
  if (row.kind === "passage") {
    return (
      <StatusBadge tone="idle">
        <TextQuote aria-hidden />
        Passage
      </StatusBadge>
    );
  }
  return <MemoryTypeBadge type={row.memoryType} />;
}

/** A passage has no lifecycle status. */
export function StatusCell({ row }: { row: MemoryListRow }) {
  return row.kind === "memory" ? <MemoryStatusLabel status={row.status} /> : null;
}

/** A passage is source text: it has no supporting sources to count. */
export function SupportCell({ row }: { row: MemoryListRow }) {
  if (row.kind === "passage") return null;
  return <div className="text-right font-mono text-subtle-foreground tabular-nums">{formatCount(row.supportCount)}</div>;
}

export function AgeCell({ row }: { row: MemoryListRow }) {
  const time = row.kind === "passage" ? row.documentTime : row.seenAt;
  return <div className="text-right text-muted-foreground">{time ? formatRelative(time) : null}</div>;
}
