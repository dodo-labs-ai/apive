import { useState } from "react";
import { ArrowUpCircle } from "lucide-react";
import { NavLink } from "react-router-dom";
import { hasUpdate, useHasMemory, useUpdateStatus } from "@/api";
import { cn } from "@/lib/cn";
import { Separator } from "@/ui/separator";
import { BrandMark } from "@/patterns";
import { findReservedRedirect, type ExtensionNavItem } from "../extension/contract";
import { useExtension } from "../extension/ExtensionProvider";
import { SETTINGS_NAV_ITEM, visibleNavGroups, type NavItem } from "../navigation";
import { ServerUpdateDialog } from "./ServerUpdateDialog";
import { APP_NAME } from "./pageTitle";

const itemClass =
  "flex h-8 items-center gap-2.5 rounded-md px-2.5 text-sm text-sidebar-foreground transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground [&_svg]:size-4 [&_svg]:shrink-0 [&_svg]:text-muted-foreground";
const activeClass = "bg-sidebar-accent font-medium text-sidebar-accent-foreground [&_svg]:text-sidebar-accent-foreground";
/** The largest count a badge spells out; anything above it reads as "99+". */
const BADGE_CAP = 99;

function NavBadge({ useCount }: { useCount: () => number | null }) {
  const count = useCount();
  if (count === null || count <= 0) return null;
  return (
    <span className="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-muted px-1.5 text-[11px] font-medium tabular-nums text-muted-foreground">
      {count > BADGE_CAP ? `${BADGE_CAP}+` : count}
    </span>
  );
}

function ProductNavLink({ item }: { item: NavItem }) {
  const extension = useExtension();
  const Icon = item.icon;
  const redirect = findReservedRedirect(extension, item.segment);
  if (redirect && !(redirect.visibleWhen?.() ?? true)) return null;
  return (
    <NavLink to={redirect?.to ?? `/${item.segment}`} className={({ isActive }) => cn(itemClass, isActive && activeClass)}>
      <Icon />
      <span className="flex-1 truncate">{item.label}</span>
      {item.useBadge ? <NavBadge useCount={item.useBadge} /> : null}
    </NavLink>
  );
}

function ExtensionNavLink({ item }: { item: ExtensionNavItem }) {
  const Icon = item.icon;
  return (
    <NavLink to={item.to} className={({ isActive }) => cn(itemClass, isActive && activeClass)}>
      {Icon ? <Icon /> : null}
      <span className="flex-1 truncate">{item.label}</span>
    </NavLink>
  );
}

function GroupTitle({ children }: { children: string }) {
  return (
    <div className="max-sm:sr-only px-2.5 pb-1.5 text-[11px] font-semibold tracking-wider text-muted-foreground uppercase">
      {children}
    </div>
  );
}

function groupExtensionItems(items: ExtensionNavItem[]): Array<[string, ExtensionNavItem[]]> {
  const groups = new Map<string, ExtensionNavItem[]>();
  for (const item of items) groups.set(item.group, [...(groups.get(item.group) ?? []), item]);
  return [...groups.entries()];
}

const DISMISSED_UPDATE = "apive.dismissedUpdateVersion";

function ServerUpdateAction() {
  const query = useUpdateStatus();
  const [open, setOpen] = useState(false);
  const [dismissed, setDismissed] = useState(() => {
    try {
      return localStorage.getItem(DISMISSED_UPDATE);
    } catch {
      return null;
    }
  });
  const status = query.data;
  if (!query.isEnabled || query.isError || !hasUpdate(status) || dismissed === status.latest_version) return null;
  const version = status.latest_version;

  function dismiss() {
    setDismissed(version);
    setOpen(false);
    try {
      localStorage.setItem(DISMISSED_UPDATE, version);
    } catch {
      // Dismiss for this session when the browser blocks storage.
    }
  }

  return (
    <>
      <button type="button" className={itemClass} onClick={() => setOpen(true)}>
        <ArrowUpCircle aria-hidden />
        <span className="truncate">Update to {version}</span>
      </button>
      <ServerUpdateDialog status={status} open={open} onOpenChange={setOpen} onDismiss={dismiss} />
    </>
  );
}

export function Sidebar() {
  const extension = useExtension();
  // The Memory pages show once the server says it has them.
  const navGroups = visibleNavGroups(useHasMemory() === true);
  const extensionGroups = groupExtensionItems(
    (extension?.navItems ?? []).filter((item) => item.visibleWhen?.() ?? true),
  );

  return (
    <aside className="flex shrink-0 items-center border-b border-sidebar-border bg-sidebar sm:h-full sm:w-60 sm:flex-col sm:items-stretch sm:border-r sm:border-b-0">
      <div className="flex h-14 shrink-0 items-center gap-2.5 px-4">
        <BrandMark className="size-7" />
        <span className="text-[15px] font-semibold tracking-tight text-foreground max-sm:sr-only">{APP_NAME}</span>
      </div>
      <nav aria-label="Main" className="flex min-w-0 flex-1 gap-1 overflow-x-auto px-2.5 py-3 sm:flex-col sm:gap-5 sm:overflow-x-hidden sm:overflow-y-auto">
        {navGroups.map((group) => (
          <div key={group.title} className="flex shrink-0 gap-px sm:flex-col">
            <GroupTitle>{group.title}</GroupTitle>
            {group.items.map((item) => (
              <ProductNavLink key={item.segment} item={item} />
            ))}
          </div>
        ))}
        <div className="flex shrink-0 gap-px sm:mt-auto sm:flex-col">
          <ServerUpdateAction />
          <ProductNavLink item={SETTINGS_NAV_ITEM} />
        </div>
        {extensionGroups.length > 0 ? (
          <>
            <Separator className="bg-sidebar-border max-sm:hidden" />
            {extensionGroups.map(([title, items]) => (
              <div key={title} className="flex shrink-0 gap-px sm:flex-col">
                <GroupTitle>{title}</GroupTitle>
                {items.map((item) => (
                  <ExtensionNavLink key={item.to} item={item} />
                ))}
              </div>
            ))}
          </>
        ) : null}
      </nav>
    </aside>
  );
}
