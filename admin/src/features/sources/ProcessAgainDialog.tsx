import { useState } from "react";
import { toast } from "sonner";
import { ApiError } from "@/api";
import { errorMessage } from "@/lib/errors";
import { formatCount, pluralize } from "@/lib/format";
import { ChoiceGroup, ConfirmDialog, type Choice } from "@/patterns";
import { useFullSync, useReReadPreview, useReReadSource } from "./api";
import { isLocalAgentBackedSource } from "./model/localAgentSources";
import type { ProcessAgainWay, Source } from "./model/types";

interface ProcessAgainDialogProps {
  /** The source to process again; null while the dialog is closed. */
  source: Source | null;
  /** The ways the source can be processed again now, in the order they are offered. */
  ways: readonly ProcessAgainWay[];
  onOpenChange: (open: boolean) => void;
}

/** What the server's refusal of a re-read means for the source. */
const REFUSALS: Record<string, string> = {
  source_has_no_documents: "This source has no documents yet. Sync it first.",
  projection_scope_transition_open: "The source's scope is changing. Process it again once that change is finished.",
};

function refusal(error: unknown): string {
  const message = errorMessage(error);
  return REFUSALS[message] ?? message;
}

/** Whether the dry run failed to answer, as a server error or a lost request does, rather than refused. */
function unanswered(error: unknown): boolean {
  return !(error instanceof ApiError) || error.status >= 500;
}

/**
 * Processes every document of a source again, one of two ways, chosen in the dialog.
 *
 * - **Process the documents again** runs the current models on the documents
 *   Apive has, the way to apply a model or adapter change. A dry run
 *   first counts the documents that can be processed and the model calls
 *   they take, and only those are queued. When the dry run cannot answer,
 *   every document is still queued; when the server refuses, the refusal
 *   shows.
 * - **Read the whole source again** is a full sync: it lists the whole source
 *   from its provider, or the device that syncs it, and processes every
 *   document, unchanged ones included, at the cost of a first sync's model
 *   calls. It repairs content a sync left stale.
 *
 * The cheaper way, the documents Apive has, is chosen first when both are
 * offered and the server accepts it.
 */
export function ProcessAgainDialog({ source, ways, onOpenChange }: ProcessAgainDialogProps) {
  const [chosen, setChosen] = useState<ProcessAgainWay | null>(null);
  const preview = useReReadPreview(source && ways.includes("stored") ? source.id : null);
  const reRead = useReReadSource();
  const fullSync = useFullSync();
  const report = preview.data;
  const readable = report?.units.filter((unit) => unit.available).map((unit) => unit.document_id) ?? [];
  const refused = preview.isError ? refusal(preview.error) : null;
  const unestimated = preview.isError && unanswered(preview.error);
  const storedRefused = refused !== null && !unestimated;
  const fallback = storedRefused && ways.includes("full") ? "full" : (ways[0] ?? "stored");
  const way = chosen !== null && ways.includes(chosen) ? chosen : fallback;
  const origin = source && isLocalAgentBackedSource(source) ? "the computer that syncs it" : "its provider";

  function storedSummary(): string {
    if (unestimated) return `Couldn't count the documents and model calls: ${refused?.replace(/\.$/, "")}. Every document is still queued, and any that can't be processed show as failed items.`;
    if (refused) return refused;
    if (!report) return "Counting the documents…";
    if (readable.length === 0) return "None of the documents can be processed again.";
    const unavailable =
      report.unavailable_unit_count > 0
        ? ` ${pluralize(report.unavailable_unit_count, "document")} can't be processed again and stay as they are.`
        : "";
    return `Runs the current models on the documents Apive has: ${pluralize(readable.length, "document")}, about ${formatCount(report.estimated_model_calls)} model calls.${unavailable}`;
  }

  const choices: Choice[] = ways.map((option) =>
    option === "stored"
      ? { value: "stored", label: "Process the documents again", description: storedSummary() }
      : {
          value: "full",
          label: "Read the whole source again",
          description: `Lists everything from ${origin} and processes every document, unchanged ones included. It takes as many model calls as the first sync.`,
        },
  );

  async function confirm() {
    if (way === "full") {
      await fullSync.mutateAsync(source!.id);
      toast.success(`Reading all of ${source!.name} again`);
      return;
    }
    await reRead.mutateAsync({ sourceId: source!.id, documentIds: report ? readable : null });
    toast.success(
      report
        ? `Processing ${pluralize(readable.length, "document")} of ${source!.name} again`
        : `Processing ${source!.name} again`,
    );
  }

  function openChange(open: boolean) {
    if (!open) setChosen(null);
    onOpenChange(open);
  }

  return (
    <ConfirmDialog
      open={source !== null}
      onOpenChange={openChange}
      title={`Process ${source?.name ?? "this source"} again`}
      description="Search keeps answering from what the source already holds while it runs."
      confirmLabel={way === "full" ? "Read source again" : "Process documents"}
      ready={way === "full" || unestimated || readable.length > 0}
      onConfirm={confirm}
    >
      <div className="space-y-1.5">
        <p id="process-again-label" className="text-sm font-medium">
          How to process it
        </p>
        <ChoiceGroup
          id="process-again"
          aria-labelledby="process-again-label"
          choices={choices}
          value={way}
          onValueChange={(value) => setChosen(value as ProcessAgainWay)}
          className="sm:grid-cols-1"
        />
      </div>
    </ConfirmDialog>
  );
}
