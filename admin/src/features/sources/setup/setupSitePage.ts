import { createContext, useContext } from "react";

/**
 * The page of a GitHub Pages site that a new GitHub repository Source was
 * opened for, by a documentation site's check of a site that needs a GitHub
 * sign-in. On a server Source the repository's tree picker suggests the
 * folder the site keeps its pages in, and shows the file that builds this
 * page; it is absent otherwise.
 */
export const SetupSitePageContext = createContext<string | undefined>(undefined);

export function useSetupSitePage(): string | undefined {
  return useContext(SetupSitePageContext);
}
