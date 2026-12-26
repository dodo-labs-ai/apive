import { ArrowUpCircle } from "lucide-react";
import { hasUpdate, useUpdateStatus } from "@/api";
import { CopyableCommand, Notice, PropertyList, StatusBadge } from "@/patterns";

export function InstallationVersionCard() {
  const query = useUpdateStatus();
  const status = query.data;
  if (!query.isEnabled || query.isError || !status?.enabled) return null;
  const available = hasUpdate(status);

  return (
    <section aria-labelledby="installation-version" className="space-y-4 rounded-xl border bg-card p-4">
      <h2 className="text-sm font-medium" id="installation-version">Apive version</h2>
      <PropertyList
        items={[
          {
            label: "Installed version",
            value: (
              <span className="inline-flex flex-wrap items-center gap-2">
                {status.current_version}
                {available ? (
                  <StatusBadge tone="live">Update available</StatusBadge>
                ) : status.latest_version === status.current_version ? (
                  <StatusBadge tone="idle">Up to date</StatusBadge>
                ) : null}
              </span>
            ),
          },
          ...(available ? [{ label: "Latest version", value: status.latest_version }] : []),
        ]}
      />
      {available ? (
        <Notice tone="live" icon={ArrowUpCircle} title={`Apive ${status.latest_version} is available`}>
          <p>Run this command on your computer to update Apive.</p>
          <CopyableCommand command={status.update_command} />
          {status.release_notes_url ? (
            <a className="inline-block underline" href={status.release_notes_url} target="_blank" rel="noreferrer">
              View release notes
            </a>
          ) : null}
        </Notice>
      ) : null}
    </section>
  );
}
