import type { components } from "@/api/schema.gen";

export type MemoryGenerationChange = components["schemas"]["MemoryGenerationResponse"];

export interface MemoryGenerationOutcome {
  tone: "success" | "warning";
  title: string;
  description?: string;
}

/** Who may turn Memory generation on or off for a source: a workspace admin, as the server enforces. */
export function canChangeMemoryGeneration(viewerRole: string | undefined): boolean {
  return viewerRole === "owner" || viewerRole === "workspace_admin";
}

// When a refused backfill can run instead, by the reason the server gave.
const BACKFILL_WAITS_FOR: Record<string, string> = {
  source_run_active: "the current sync finishes",
  source_paused: "the source is resumed",
  source_not_active: "the source is active again",
  projection_scope_transition_open: "the scope change finishes",
};

/** What turning Memory generation on or off did, for a toast. */
export function memoryGenerationOutcome(change: MemoryGenerationChange): MemoryGenerationOutcome {
  if (!change.enabled) {
    return {
      tone: "success",
      title: "Memory creation turned off",
      description: "Later syncs keep the source searchable without creating memories. Its existing memories stay.",
    };
  }
  const backfill = change.backfill;
  if (!backfill || backfill.queued) {
    const count = backfill?.document_count ?? 0;
    return {
      tone: "success",
      title: "Memory creation turned on",
      description: count > 0 ? `Creating memories from ${count === 1 ? "1 item" : `${count} items`}.` : undefined,
    };
  }
  if (backfill.reason === "source_has_no_documents") {
    return { tone: "success", title: "Memory creation turned on", description: "Memories are created as the source syncs items." };
  }
  const waitsFor = (backfill.reason && BACKFILL_WAITS_FOR[backfill.reason]) ?? "it can run";
  return {
    tone: "warning",
    title: "Memory creation turned on",
    description: `Its current items were not processed yet. Use Process again once ${waitsFor} to create memories from them now; later syncs create them from changed items.`,
  };
}
