import { Copy } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/ui/button";

interface ReadOnlyValueProps {
  label: string;
  value: string;
  /** Why it cannot be changed here, such as "Set when the source was created.". */
  hint: string;
  id: string;
  /** Offers a Copy button, for a value worth pasting elsewhere, such as a URL, where the page can copy. */
  copyable?: boolean;
  /** What is wrong with the stored value, such as an issue a save was refused for. */
  error?: string;
}

/**
 * A setting that cannot be changed here, as a plain value with its label and
 * the reason in its hint, not a disabled input, with a Copy button when the
 * value is worth pasting elsewhere. It takes focus when a form moves focus to
 * it, such as to a setting a save was refused for, and then says what is wrong
 * with it.
 */
export function ReadOnlyValue({ label, value, hint, id, copyable = true, error }: ReadOnlyValueProps) {
  const labelId = `${id}-label`;
  const hintId = `${id}-hint`;
  const errorId = `${id}-error`;
  // The Clipboard API exists only on a secure origin, such as https or localhost; elsewhere the value is selected by hand.
  const canCopy = copyable && window.isSecureContext && navigator.clipboard !== undefined;
  function copy() {
    navigator.clipboard.writeText(value).then(
      () => toast.success(`${label} copied`),
      () => toast.error("Could not copy"),
    );
  }
  return (
    <div
      id={id}
      role="group"
      tabIndex={-1}
      aria-labelledby={labelId}
      aria-describedby={error ? `${hintId} ${errorId}` : hintId}
      className="space-y-1.5 outline-none"
    >
      <p id={labelId} className="text-sm font-medium">
        {label}
      </p>
      <div className="flex min-w-0 items-center gap-1.5">
        <p className="min-w-0 text-sm break-all">{value}</p>
        {canCopy ? (
          <Button type="button" size="icon-sm" variant="ghost" aria-label={`Copy ${label}`} onClick={copy}>
            <Copy aria-hidden />
          </Button>
        ) : null}
      </div>
      <p id={hintId} className="text-xs text-muted-foreground">
        {hint}
      </p>
      {error ? (
        <p id={errorId} className="text-xs text-tone-danger-foreground">
          {error}
        </p>
      ) : null}
    </div>
  );
}
