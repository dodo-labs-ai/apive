import { toast } from "sonner";
import { errorMessage } from "@/lib/errors";
import { Switch } from "@/ui/switch";
import { useMemoryGeneration, useSetMemoryGeneration } from "./api";
import { canChangeMemoryGeneration, memoryGenerationOutcome } from "./model/memoryGeneration";
import type { Source } from "./model/types";

/**
 * Whether the Memory module creates memories from this source. A workspace
 * admin turns it on or off; anyone else sees the setting. Shown only on a
 * server that has Memory.
 */
export function SourceMemoryGeneration({ source }: { source: Source }) {
  const generation = useMemoryGeneration(source.id, true);
  const setGeneration = useSetMemoryGeneration();
  if (generation.data === undefined) return <span className="text-muted-foreground">{generation.isError ? "Unavailable" : "…"}</span>;
  const enabled = generation.data.enabled;
  if (!canChangeMemoryGeneration(source.ownership?.viewer_role)) return <span>{enabled ? "On" : "Off"}</span>;

  const change = (next: boolean) =>
    setGeneration.mutate(
      { sourceId: source.id, enabled: next },
      {
        onSuccess: (result) => {
          const outcome = memoryGenerationOutcome(result);
          (outcome.tone === "warning" ? toast.warning : toast.success)(outcome.title, { description: outcome.description });
        },
        onError: (error) => toast.error("Could not change memory creation", { description: errorMessage(error) }),
      },
    );

  return (
    <Switch
      aria-label={`Create memories from ${source.name}`}
      checked={setGeneration.isPending ? setGeneration.variables?.enabled ?? enabled : enabled}
      disabled={setGeneration.isPending}
      onCheckedChange={change}
    />
  );
}
