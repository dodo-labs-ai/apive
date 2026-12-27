/** Both distributions provide the apive command. Only the full package runs a local server. */
export function installCommands({ oss, browser }: { oss: boolean; browser: boolean }) {
  const name = oss ? "apive" : "apive-collector";
  const requirement = browser ? `'${name}[browser]'` : name;
  return {
    uv: `uv tool install --python 3.12 ${requirement}`,
    pipx: `pipx install --python python3.12 ${requirement}`,
  };
}

export const DAEMON_STATUS_COMMAND = "apive daemon status";
export const DAEMON_START_COMMAND = "apive daemon start";
export const DEVICE_UPGRADE_COMMAND = "apive upgrade";
