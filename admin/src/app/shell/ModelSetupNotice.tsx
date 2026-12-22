import { AlertTriangle } from "lucide-react";
import { Link, useLocation } from "react-router-dom";
import { useModelSettings } from "@/api";
import { Notice } from "@/patterns";
import { buttonVariants } from "@/ui/button";
import { useExtension } from "../extension/ExtensionProvider";
import { modelSetupMessages, settingsLinkTarget, showsModelSetup } from "./modelSetup";

function ModelNotices({ settingsPath }: { settingsPath: string }) {
  const { query: settings, kinds } = useModelSettings("notice");
  if (!settings.isSuccess) return null;
  const messages = modelSetupMessages(settings.data, kinds.includes("generation"));
  if (messages.length === 0) return null;
  return (
    <div className="mb-5 space-y-3">
      {messages.map((message) => (
        <Notice
          key={message.title}
          tone="warn"
          icon={AlertTriangle}
          title={message.title}
          action={
            <Link to={settingsPath} className={buttonVariants({ variant: "outline", size: "sm", className: "text-foreground" })}>
              {settings.data.writable ? "Open Settings" : "View settings"}
            </Link>
          }
        >
          {message.body}
        </Notice>
      ))}
    </div>
  );
}

/**
 * Tells the user, above every product page but Settings, what about the
 * models keeps Apive from working fully: no generation model is ready where
 * the Memory module writes memories with it, or vector search is off until
 * the search index has been rebuilt. It stays silent while the settings load
 * and when they cannot be read: the page below reports its own failures.
 */
export function ModelSetupNotice() {
  const { pathname } = useLocation();
  const settingsPath = settingsLinkTarget(useExtension());
  return settingsPath && showsModelSetup(pathname) ? <ModelNotices settingsPath={settingsPath} /> : null;
}
