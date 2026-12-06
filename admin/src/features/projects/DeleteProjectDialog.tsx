import { useHasMemory } from "@/api";
import { errorMessage } from "@/lib/errors";
import { ConfirmDialog } from "@/patterns";
import { useDeleteProject, useProjectDeletionImpact } from "./api";
import { deleteProjectDescription, deletedProjectNotice } from "./model/projectDeletion";
import type { Project } from "./model/types";

interface DeleteProjectDialogProps {
  /** The project to delete; the dialog is open while this is set. */
  project: Project | null;
  onOpenChange: (open: boolean) => void;
  /** Receives the notice that states how many sources stopped writing to the project and, with the Memory module, how many memories moved. */
  onDeleted: (notice: string) => void;
}

/**
 * The one delete confirmation for projects, used by the list and the detail
 * page. It states which sources stop writing to the project and, where the
 * server has the Memory module, which memories move, then asks for the project
 * code before deleting.
 */
export function DeleteProjectDialog({ project, onOpenChange, onDeleted }: DeleteProjectDialogProps) {
  const deleteProject = useDeleteProject();
  const impact = useProjectDeletionImpact(project?.id ?? null);
  const hasMemory = useHasMemory() === true;
  const description = impact.isSuccess
    ? deleteProjectDescription(hasMemory ? impact.data.memory_count : null, impact.data.source_count)
    : impact.isError
      ? `Could not check what the delete changes. ${errorMessage(impact.error)}`
      : "Checking what the delete changes…";
  return (
    <ConfirmDialog
      open={project !== null}
      onOpenChange={onOpenChange}
      title={`Delete ${project?.name ?? "project"}?`}
      description={description}
      continueLabel="Continue"
      confirmationText={project?.key}
      confirmLabel="Delete project"
      tone="danger"
      ready={impact.isSuccess && !impact.isFetching}
      onConfirm={async () => {
        if (!project) return;
        const deletion = await deleteProject.mutateAsync(project.id);
        onDeleted(
          deletedProjectNotice(project.name, hasMemory ? deletion.rebucketed_count : null, deletion.released_source_count),
        );
      }}
    />
  );
}
