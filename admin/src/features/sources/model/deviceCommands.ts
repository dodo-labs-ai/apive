/** Both distributions provide the apive command. Only the full package runs a local server. */
export function installCommands({ oss }: { oss: boolean }) {
  const name = oss ? "apive" : "apive-collector";
  return {
    uv: `uv tool install --python 3.12 ${name}`,
    pipx: `pipx install --python python3.12 ${name}`,
  };
}

export const BROWSER_ENABLE_COMMAND = "apive browser enable";
export const DAEMON_STATUS_COMMAND = "apive daemon status";
export const DAEMON_START_COMMAND = "apive daemon start";
export const DEVICE_UPGRADE_COMMAND = "apive upgrade";
