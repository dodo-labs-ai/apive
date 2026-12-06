import type { ComponentType } from "react";
import { Navigate, type RouteObject } from "react-router-dom";
import { extensionRoutes, reservedRedirect, type AdminExtension, type ReservedRouteSegment } from "./extension/contract";
import { HOME_SEGMENT } from "./navigation";
import { AppShell } from "./shell/AppShell";
import { NotFoundPage } from "./shell/NotFoundPage";
import { RequiresMemory } from "./shell/RequiresMemory";

interface ProductRoute {
  segment: ReservedRouteSegment;
  /** Loads the page on first visit, so each page ships in its own chunk. */
  load: () => Promise<ComponentType>;
  /** Whether the page belongs to the Memory module, which a server without it does not serve. */
  memory?: boolean;
}

const PRODUCT_ROUTES: ProductRoute[] = [
  { segment: "memories", load: () => import("@/features/memories").then((module) => module.MemoriesRoutes), memory: true },
  { segment: "review", load: () => import("@/features/review").then((module) => module.ReviewPage), memory: true },
  { segment: "sources", load: () => import("@/features/sources").then((module) => module.SourcesRoutes) },
  { segment: "settings", load: () => import("@/features/settings").then((module) => module.SettingsPage) },
  { segment: "entities", load: () => import("@/features/entities").then((module) => module.EntitiesRoutes), memory: true },
  { segment: "evaluation", load: () => import("@/features/evaluation").then((module) => module.EvaluationPage), memory: true },
  { segment: "projects", load: () => import("@/features/projects").then((module) => module.ProjectsRoutes) },
];

async function loadPage({ load, memory }: ProductRoute): Promise<ComponentType> {
  const Page = await load();
  if (!memory) return Page;
  return function MemoryPage() {
    return (
      <RequiresMemory>
        <Page />
      </RequiresMemory>
    );
  };
}

/** Product routes first, then extension routes; a reserved segment an extension redirects goes to its page. */
export function buildRoutes(extension: AdminExtension | undefined): RouteObject[] {
  const product: RouteObject[] = PRODUCT_ROUTES.map((route) => {
    const redirect = reservedRedirect(extension, route.segment);
    if (redirect) return { path: `${route.segment}/*`, element: <Navigate to={redirect} replace /> };
    return { path: `${route.segment}/*`, lazy: async () => ({ Component: await loadPage(route) }) };
  });
  return [
    {
      element: <AppShell />,
      children: [
        { index: true, element: <Navigate to={`/${HOME_SEGMENT}`} replace /> },
        ...product,
        ...extensionRoutes(extension),
        { path: "*", element: <NotFoundPage /> },
      ],
    },
  ];
}
