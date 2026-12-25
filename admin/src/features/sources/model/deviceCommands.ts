/** The commands a person runs on their computer to make it collect a Source. */
// Cloud can offer apive-collector once its release is available on PyPI.
export const CLI_INSTALL_COMMAND = "uv tool install --python 3.12 apive";
export const PIPX_INSTALL_COMMAND = "pipx install --python python3.12 apive";
export const DAEMON_STATUS_COMMAND = "apive daemon status";
export const DAEMON_START_COMMAND = "apive daemon start";
export const DEVICE_UPGRADE_COMMAND = "apive upgrade";
