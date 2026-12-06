import type { ReactNode } from "react";
import { Navigate } from "react-router-dom";
import { useHasMemory } from "@/api";
import { HOME_SEGMENT } from "../navigation";

/** Shows a Memory page once the server says it has the module, and sends it home on one that has not. */
export function RequiresMemory({ children }: { children: ReactNode }) {
  const hasMemory = useHasMemory();
  if (hasMemory === undefined) return null;
  return hasMemory ? children : <Navigate to={`/${HOME_SEGMENT}`} replace />;
}
