import { useModelSettings } from "@/api";
import { errorMessage } from "@/lib/errors";
import { ErrorNotice, PageHeader } from "@/patterns";
import { Skeleton } from "@/ui/skeleton";
import { useModelProviders } from "./api";
import { InstallationVersionCard } from "./InstallationVersionCard";
import { ModelSettingsView } from "./ModelSettingsView";

function LoadError({ query }: { query: { error: unknown; refetch: () => unknown } }) {
  return <ErrorNotice title="Couldn't load settings" message={errorMessage(query.error)} onRetry={() => void query.refetch()} />;
}

export function SettingsPage() {
  const { query: settings, kinds } = useModelSettings("page");
  const providers = useModelProviders();
  return (
    <div className="max-w-3xl space-y-5">
      <PageHeader title="Settings" />
      {settings.isError ? (
        <LoadError query={settings} />
      ) : providers.isError ? (
        <LoadError query={providers} />
      ) : settings.isPending || providers.isPending ? (
        <div aria-busy className="space-y-4">
          {kinds.map((kind) => <Skeleton key={kind} className="h-80 rounded-xl" />)}
        </div>
      ) : (
        <ModelSettingsView kinds={kinds} settings={settings.data} providers={providers.data} />
      )}
      <InstallationVersionCard />
    </div>
  );
}
