import { Outlet } from "react-router-dom";
import { DocumentTitle } from "./DocumentTitle";
import { ModelSetupNotice } from "./ModelSetupNotice";
import { Sidebar } from "./Sidebar";
import { Topbar } from "./Topbar";

export function AppShell() {
  return (
    <div className="flex h-dvh flex-col overflow-hidden sm:flex-row">
      <DocumentTitle />
      <Sidebar />
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <Topbar />
        <main className="flex-1 overflow-y-auto">
          <div className="mx-auto w-full max-w-[1280px] px-4 py-6 sm:px-6">
            <ModelSetupNotice />
            <Outlet />
          </div>
        </main>
      </div>
    </div>
  );
}
