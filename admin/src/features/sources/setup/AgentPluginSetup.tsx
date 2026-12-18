import { useState } from "react";
import { useHasMemory } from "@/api";
import { CopyableCommand } from "@/patterns";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/ui/dialog";
import { AGENT_PLUGIN_SETUPS, type AgentPluginSetup } from "../model/agentPlugins";
import { SourceIcon } from "../SourceIcon";

/** The origin of a Memory an agent saves on request; its brand mark is the agent's. */
const AGENT_MEMORY_SOURCE_TYPE = "user_memory";

/** What the plugin gives an agent: search over the Sources, and on a server with Memory, Memories too. */
function pluginToolsText(name: string, hasMemory: boolean): string {
  return hasMemory
    ? `The Apive plugin gives ${name} memory tools: it searches your memories while it works, and when you ask it to remember something it saves one private memory after you confirm.`
    : `The Apive plugin lets ${name} search what your sources hold while it works, and open the document behind each passage it uses.`;
}

function PluginSetupDialog({
  setup,
  hasMemory,
  open,
  onOpenChange,
}: {
  setup: AgentPluginSetup;
  hasMemory: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Set up {setup.name}</DialogTitle>
          <DialogDescription>
            {pluginToolsText(setup.name, hasMemory)} It records nothing on its own, and nothing else is set up here.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <div className="space-y-2">
            <p className="text-sm text-muted-foreground">{setup.runFrom}</p>
            {setup.commands.map((command) => (
              <CopyableCommand key={command} command={command} />
            ))}
          </div>
          <p className="text-xs text-muted-foreground">
            To reach an Apive other than the default, set <code className="font-mono">APIVE_API_URL</code>, and{" "}
            <code className="font-mono">APIVE_API_TOKEN</code> when that server asks for a token. The plugin README
            explains how it chooses a workspace.
          </p>
        </div>
        <DialogFooter showCloseButton />
      </DialogContent>
    </Dialog>
  );
}

/**
 * The type picker's "Coding agent integrations": Codex and Claude Code, each
 * opening the commands that install its Apive plugin. The plugin adds MCP
 * tools, and creates no Source, so the picker offers no setup page. Its copy
 * names Memory only on a server that has it.
 */
export function AgentPluginSetupSection() {
  const hasMemory = useHasMemory() === true;
  const [selected, setSelected] = useState<AgentPluginSetup>(AGENT_PLUGIN_SETUPS[0]!);
  const [open, setOpen] = useState(false);
  return (
    <section aria-labelledby="agent-integrations-heading" className="space-y-3">
      <div className="space-y-1">
        <h2 id="agent-integrations-heading" className="text-base font-medium">
          Coding agent integrations
        </h2>
        <p className="text-sm text-muted-foreground">
          {hasMemory
            ? "Let your coding agent search Apive and save what you ask it to remember."
            : "Let your coding agent search your sources and cite them."}
        </p>
      </div>
      <ul aria-label="Coding agents" className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        {AGENT_PLUGIN_SETUPS.map((setup) => (
          <li key={setup.client}>
            <button
              type="button"
              className="flex h-full w-full flex-col gap-2 rounded-lg border p-4 text-left outline-none transition-colors hover:bg-muted/50 focus-visible:ring-3 focus-visible:ring-ring/50"
              onClick={() => {
                setSelected(setup);
                setOpen(true);
              }}
            >
              <span className="flex items-center gap-2.5">
                <SourceIcon type={AGENT_MEMORY_SOURCE_TYPE} client={setup.client} className="size-5" />
                <span className="font-medium text-foreground">{setup.name}</span>
              </span>
              <span className="text-sm text-muted-foreground">
                {hasMemory
                  ? `Install the Apive plugin to give ${setup.name} memory tools.`
                  : `Install the Apive plugin so ${setup.name} can search your sources.`}
              </span>
            </button>
          </li>
        ))}
      </ul>
      <PluginSetupDialog setup={selected} hasMemory={hasMemory} open={open} onOpenChange={setOpen} />
    </section>
  );
}
