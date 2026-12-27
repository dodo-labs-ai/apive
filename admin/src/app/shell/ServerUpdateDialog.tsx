import type { UpdateStatus } from "@/api";
import { CopyableCommand } from "@/patterns";
import { Button } from "@/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/ui/dialog";

interface ServerUpdateDialogProps {
  status: UpdateStatus & { latest_version: string; update_command: string };
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onDismiss: () => void;
}

export function ServerUpdateDialog({ status, open, onOpenChange, onDismiss }: ServerUpdateDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>Update Apive to {status.latest_version}</DialogTitle>
          <DialogDescription>
            This server runs Apive {status.current_version}. Run this command on your computer to update it.
          </DialogDescription>
        </DialogHeader>
        <CopyableCommand command={status.update_command} />
        {status.release_notes_url ? (
          <a className="w-fit underline" href={status.release_notes_url} target="_blank" rel="noreferrer">
            View release notes
          </a>
        ) : null}
        <DialogFooter>
          <Button variant="ghost" onClick={onDismiss}>Dismiss</Button>
          <Button variant="outline" onClick={() => onOpenChange(false)}>Close</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
