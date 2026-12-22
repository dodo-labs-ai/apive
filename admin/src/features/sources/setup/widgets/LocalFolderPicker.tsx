import { useMutation } from "@tanstack/react-query";
import { FolderOpen, Loader2 } from "lucide-react";
import { errorMessage } from "@/lib/errors";
import { Button } from "@/ui/button";
import { Input } from "@/ui/input";
import { useLocalSetupJob } from "../../useLocalSetupJob";
import { useSetupDevice } from "../setupDevice";
import type { ConfigControlProps } from "../widgets";

/**
 * The folder a local markdown Source reads: a path the person types, or one
 * chosen in the native folder picker through local sync
 * (`local_markdown_pick_root`), which opens on the computer chosen in Where
 * it runs, or on the Source's execution device. Closing the picker without
 * choosing keeps the path as it was.
 */
export default function LocalFolderPicker(props: ConfigControlProps) {
  const deviceId = useSetupDevice();
  return <FolderOnDevice key={deviceId} {...props} deviceId={deviceId} />;
}

function FolderOnDevice({ field, id, describedBy, value, onChange, onBlur, invalid, deviceId }: ConfigControlProps & { deviceId?: string }) {
  const path = typeof value === "string" ? value : "";
  const pickRoot = useLocalSetupJob("local_markdown_pick_root");
  const pick = useMutation({
    mutationFn: () =>
      pickRoot({ deviceId, payload: { title: "Choose folder to sync", initial_directory: path.trim() || null } }),
  });

  // A per-call handler is discarded when the person changes computer or leaves this step.
  function chooseFolder() {
    pick.mutate(undefined, {
      onSuccess: (result) => {
        const root = result.root?.trim();
        if (result.cancelled || !root) return;
        onChange(root);
        onBlur?.();
      },
    });
  }

  return (
    <div className="space-y-1.5">
      <div className="flex gap-2">
        <Input
          id={id}
          aria-describedby={describedBy}
          aria-invalid={invalid || undefined}
          className="font-mono"
          autoComplete="off"
          placeholder={field.placeholder}
          value={path}
          onChange={(event) => onChange(event.target.value)}
          onBlur={onBlur}
        />
        <Button type="button" variant="outline" disabled={!deviceId || pick.isPending} onClick={chooseFolder}>
          {pick.isPending ? <Loader2 aria-hidden className="animate-spin" /> : <FolderOpen aria-hidden />}
          {pick.isPending ? "Waiting for your choice…" : "Choose folder"}
        </Button>
      </div>
      {!deviceId ? <p className="text-xs text-muted-foreground">Connect a computer before opening its folder picker.</p> : null}
      {pick.isError ? (
        <p role="alert" className="text-xs text-tone-danger-foreground">
          {errorMessage(pick.error)}
        </p>
      ) : null}
    </div>
  );
}
