import { AlertTriangle, CheckCircle2, GitBranch, Loader2 } from "lucide-react";
import type { ReactNode } from "react";
import { errorMessage } from "@/lib/errors";
import { Notice } from "@/patterns";
import { Button } from "@/ui/button";
import { siteCheckRefusal } from "./model/documentationSite";
import { configIssuesOf } from "./model/setupIssues";
import type { SiteCheckState } from "./useSiteCheck";

interface SiteCheckStatusProps {
  /** The id Site URL's `aria-describedby` names, so the status is read with the field. */
  id: string;
  /** The latest check of Site URL from where the Source runs; null before one. */
  state: SiteCheckState | null;
  /** The Source runs on My computer, so the check runs there. */
  onComputer: boolean;
  /**
   * On My computer, while the site cannot be checked yet: no computer is chosen (null), or the chosen one, named,
   * is not ready, which its card below says.
   */
  awaitsComputer: { computer: string | null } | null;
  /** Opens a new GitHub repository Source for a site that needs a GitHub sign-in. */
  onUseRepository: () => void;
  /** Checks Site URL again, for a site that did not answer or a check that could not run; the status then takes focus. */
  onCheckAgain: () => void;
}


/**
 * What the site check says about Site URL, just below it (Documentation
 * website source §2): one status at a time. A check in progress and a site
 * that opens are plain lines; a site that needs a sign-in or does not answer,
 * and a check that could not run, are notices that say what to do. A site
 * that needs a GitHub sign-in offers Use the repository, and one that did not
 * answer, or a check that could not run, offers Check again. A check the server
 * could not run says so in fixed words; one on the computer says what that
 * computer needs. Site URL names
 * the status as its description, and a status that refuses it marks it
 * invalid ({@link siteCheckRefuses}).
 */
export function SiteCheckStatus(props: SiteCheckStatusProps) {
  const status = siteCheckStatus(props);
  // Check again sits in the status it replaces, so the status takes focus and reads the new answer.
  return status === null ? null : (
    <div id={props.id} tabIndex={-1} className="outline-none">
      {status}
    </div>
  );
}

function siteCheckStatus({ state, onComputer, awaitsComputer, onUseRepository, onCheckAgain }: SiteCheckStatusProps): ReactNode {
  if (awaitsComputer) {
    return (
      <p className="text-xs text-muted-foreground">
        {awaitsComputer.computer
          ? `The site is checked from ${awaitsComputer.computer} once it is ready. Its status is below.`
          : "The site is checked from the computer that runs this source. Choose it below."}
      </p>
    );
  }
  if (state === null) return null;
  if (state.status === "checking") {
    return (
      <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
        <Loader2 aria-hidden className="size-4 animate-spin" />
        {onComputer ? "Checking the site from your computer…" : "Checking the site…"}
      </p>
    );
  }
  const checkAgain = (
    <Button type="button" size="sm" variant="outline" onClick={onCheckAgain}>
      Check again
    </Button>
  );
  if (state.status === "failed") {
    // A URL the check refuses, such as one that is not HTTPS, is an issue at Site URL, which config-check shows there.
    if (configIssuesOf(state.error)) return null;
    return (
      <Notice tone="danger" icon={AlertTriangle} title="Could not check the site" action={checkAgain}>
        {onComputer ? errorMessage(state.error) : "MemForge could not run the check. Check again."}
      </Notice>
    );
  }
  const refusal = siteCheckRefusal(state.answer, onComputer);
  if (refusal === null) {
    return (
      <p role="status" className="flex items-center gap-2 text-sm">
        <CheckCircle2 aria-hidden className="size-4 text-tone-ok-foreground" />
        The site opens without a sign-in.
      </p>
    );
  }
  return (
    <Notice
      tone={refusal.tone}
      icon={refusal.usesRepository ? GitBranch : AlertTriangle}
      title={refusal.title}
      action={
        refusal.usesRepository ? (
          <Button type="button" size="sm" variant="outline" onClick={onUseRepository}>
            Use the repository
          </Button>
        ) : state.answer.outcome === "unreachable" ? (
          checkAgain
        ) : undefined
      }
    >
      {refusal.message}
    </Notice>
  );
}
