import { memoryPath, reviewPath } from "@/lib/paths";
import type { Memory, MemoryRelation, MemorySourceRef, RankedMemory, SearchHit } from "./types";

export type RelationHint =
  | { kind: "conflicts"; count: number; target: string }
  | { kind: "updated"; target: string };

/** Where a Memory belongs and who reads it. */
export interface MemoryContext {
  projectKey: string | null;
  isPrivate: boolean;
  sources: MemorySourceRef[];
}

/** One Memory row of the Memories list, from the admin listing or from ranked search. */
export interface MemoryRow {
  kind: "memory";
  id: string;
  content: string;
  memoryType: string;
  status: string;
  /** Null for a ranked search result, which does not report project, access or sources. */
  context: MemoryContext | null;
  /** How many sources currently support the Memory. */
  supportCount: number;
  /** When the Memory was created, or last observed for a ranked search result. */
  seenAt: string | null;
  relationHints: RelationHint[];
  /** Where opening the row goes: the review a listed Memory waits for, else its detail. */
  target: string;
}

/** A Memory a passage holds, as its passage row names it. */
export interface HeldMemory {
  id: string;
  summary: string;
  target: string;
}

/** A Source Passage that ranked search found, with the Memories whose Evidence it holds. */
export interface PassageRow {
  kind: "passage";
  id: string;
  /** The Source Unit's title: its kind, then one `name: value` line per value. */
  title: string;
  headingPath: string[];
  text: string;
  /** The source's time for the passage's content, when the source reports one. */
  documentTime: string | null;
  /** Best ranked first. */
  memories: HeldMemory[];
}

/** One row of the Memories list. */
export type MemoryListRow = MemoryRow | PassageRow;

/** Visible only to its owner, as memories from an "Only me" source are. */
export const PRIVATE_VISIBILITY = "private";

/** The relations a reader must weigh: conflicts, and a newer Memory that updates this one. */
export function relationHints(memoryId: string, relations: readonly MemoryRelation[]): RelationHint[] {
  const hints: RelationHint[] = [];
  const conflicts = relations.filter((relation) => relation.label === "contradicts").length;
  if (conflicts > 0) hints.push({ kind: "conflicts", count: conflicts, target: memoryPath(memoryId) });
  const newer = relations.find((relation) => relation.label === "updates" && relation.role === "older");
  if (newer) hints.push({ kind: "updated", target: memoryPath(newer.counterpart.memory_id) });
  return hints;
}

export function memoryRow(memory: Memory): MemoryRow {
  const relations = memory.relations ?? [];
  return {
    kind: "memory",
    id: memory.id,
    content: memory.content,
    memoryType: memory.memory_type,
    status: memory.status,
    context: {
      projectKey: memory.project_key ?? null,
      isPrivate: memory.visibility === PRIVATE_VISIBILITY,
      sources: memory.sources ?? [],
    },
    supportCount: memory.corroboration_count,
    seenAt: memory.created_at ?? null,
    relationHints: relationHints(memory.id, relations),
    target: memory.open_review_id ? reviewPath(memory.open_review_id) : memoryPath(memory.id),
  };
}

/** A ranked Memory opens its detail, which links to any review the Memory waits for. */
function rankedMemoryRow(memory: RankedMemory): MemoryRow {
  return {
    kind: "memory",
    id: memory.memory_id,
    content: memory.summary,
    memoryType: memory.memory_type,
    status: memory.status,
    context: null,
    supportCount: memory.corroborated_by,
    seenAt: memory.last_observed_at ?? null,
    relationHints: relationHints(memory.memory_id, memory.relations ?? []),
    target: memoryPath(memory.memory_id),
  };
}

export function searchHitRow(hit: SearchHit): MemoryListRow {
  if (hit.kind === "memory") return rankedMemoryRow(hit);
  return {
    kind: "passage",
    id: hit.passage.id,
    title: hit.passage.title,
    headingPath: hit.passage.heading_path,
    text: hit.passage.text,
    documentTime: hit.passage.document_time ?? null,
    memories: hit.memories.map((memory) => ({
      id: memory.memory_id,
      summary: memory.summary,
      target: memoryPath(memory.memory_id),
    })),
  };
}

/** The first source a row names, and how many more it has. */
export function sourceSummary(sources: readonly MemorySourceRef[]): { first: MemorySourceRef; more: number } | null {
  const [first, ...rest] = sources;
  return first ? { first, more: rest.length } : null;
}

/** Sources MemForge itself records: people add and correct Memories without a configured source. */
const VIRTUAL_SOURCE_NAMES: Readonly<Record<string, string>> = {
  user_memory: "Added manually",
  user_correction: "Correction",
};

/** A source's name, falling back to its type's display name for sources without one. */
export function sourceName(source: MemorySourceRef, typeLabels: Readonly<Record<string, string>>): string {
  return source.name ?? VIRTUAL_SOURCE_NAMES[source.source_type] ?? typeLabels[source.source_type] ?? source.source_type;
}
