import type { components, ProjectListItem } from "@/api";

/** A project as the list returns it. */
export type Project = ProjectListItem;

/** A project as creating it returns it. */
export type ProjectResponse = components["schemas"]["ProjectResponse"];
