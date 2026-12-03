import { cn } from "@/lib/cn";

export interface NavSection {
  key: string;
  label: string;
  /** How many inputs of the section need correcting. */
  errorCount?: number;
}

interface SectionNavProps {
  sections: readonly NavSection[];
  /** The section in view. */
  current: string;
  onSelect: (key: string) => void;
  "aria-label": string;
  className?: string;
}

function issueText(count: number): string {
  return count === 1 ? "1 issue" : `${count} issues`;
}

/**
 * The sections of a long settings page, unnumbered, since they can be read
 * and changed in any order. It marks the section in view and any section
 * with inputs to correct; choosing one moves to it.
 */
export function SectionNav({ sections, current, onSelect, "aria-label": label, className }: SectionNavProps) {
  return (
    <nav aria-label={label} className={cn("min-w-0", className)}>
      <ul className="space-y-0.5">
        {sections.map((section) => {
          const isCurrent = section.key === current;
          const errors = section.errorCount ?? 0;
          return (
            <li key={section.key}>
              <button
                type="button"
                aria-current={isCurrent ? "location" : undefined}
                aria-label={errors > 0 ? `${section.label}, ${issueText(errors)}` : section.label}
                onClick={() => onSelect(section.key)}
                className={cn(
                  "block w-full rounded-md border-l-2 border-transparent px-2.5 py-1.5 text-left outline-none transition-colors hover:bg-muted/60 focus-visible:ring-3 focus-visible:ring-ring/50",
                  isCurrent && "border-primary bg-muted",
                )}
              >
                <span className={cn("block text-sm", isCurrent ? "font-medium text-foreground" : "text-subtle-foreground")}>
                  {section.label}
                </span>
                {errors > 0 ? <span className="block text-xs text-tone-danger-foreground">{issueText(errors)}</span> : null}
              </button>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}
