import { Activity, Brain, Files, KanbanSquare, Settings, ShieldCheck, Tags, type LucideIcon } from "lucide-react";
import { useOpenReviewCount } from "@/api";
import type { ReservedRouteSegment } from "./extension/contract";

export interface NavItem {
  segment: ReservedRouteSegment;
  label: string;
  icon: LucideIcon;
  /** A hook that reads the count the item shows beside its label; nothing shows while it is null or zero. */
  useBadge?: () => number | null;
  /** Whether the navigation item only appears on servers with the Memory module. */
  memory?: boolean;
}

export interface NavGroup {
  title: string;
  items: NavItem[];
}

export const NAV_GROUPS: NavGroup[] = [
  {
    title: "Knowledge",
    items: [
      { segment: "memories", label: "Memories", icon: Brain, memory: true },
      { segment: "entities", label: "Entities", icon: Tags, memory: true },
    ],
  },
  {
    title: "Curate",
    items: [
      { segment: "review", label: "Review", icon: ShieldCheck, useBadge: useOpenReviewCount, memory: true },
      { segment: "evaluation", label: "Evaluation", icon: Activity, memory: true },
    ],
  },
  {
    title: "Connect",
    items: [
      { segment: "sources", label: "Sources", icon: Files },
      { segment: "projects", label: "Projects", icon: KanbanSquare, memory: true },
    ],
  },
];

export const SETTINGS_NAV_ITEM: NavItem = { segment: "settings", label: "Settings", icon: Settings };

/** The groups and items a server shows: one without the Memory module has no Memory pages. */
export function visibleNavGroups(hasMemory: boolean): NavGroup[] {
  return NAV_GROUPS.map((group) => ({
    ...group,
    items: group.items.filter((item) => hasMemory || !item.memory),
  })).filter((group) => group.items.length > 0);
}

/** The page the app opens on. */
export const HOME_SEGMENT: ReservedRouteSegment = "sources";
