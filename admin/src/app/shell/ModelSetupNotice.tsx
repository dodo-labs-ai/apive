import { AlertTriangle } from "lucide-react";
import { Link, useLocation } from "react-router-dom";
import { useHasMemory, useModelSettings } from "@/api";
import { Notice } from "@/patterns";
import { buttonVariants } from "@/ui/button";
import { useExtension } from "../extension/ExtensionProvider";
import { modelSetupMessages, settingsLinkTarget, showsModelSetup } from "./modelSetup";

function ModelNotices() {
  const settings = useModelSettings();
  const settingsPath = settingsLinkTarget(useExtension());
  // Until the server says whether it has the Memory module, the generation model's notice waits.
  const hasMemory = useHasMemory() === true;
  const messages = settings.data ? modelSetupMessages(settings.data, hasMemory) : [];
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
            settingsPath ? (
              <Link to={settingsPath} className={buttonVariants({ variant: "outline", size: "sm", className: "text-foreground" })}>
                Open Settings
              </Link>
            ) : null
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
  return showsModelSetup(pathname) ? <ModelNotices /> : null;
}
