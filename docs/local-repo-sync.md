# Local repository sync

A Local Repository Source reads the files of a folder on one of your
computers, its execution device. The Apive daemon on that computer walks the
folder with the Source's include and exclude patterns, reads each file and
hands what it read to the server; the server owns conversion, normalization,
source passages and document lifecycle reconciliation.

## Setup

`apive web` (or Docker Compose, if you use containers) starts the API and admin
UI. For local sync, run `apive setup` once on the host. All folders on that
computer share the same login service for the active server. You can skip setup
when the computer is already connected.

1. Open **Sources → Add source → Local Repository**. If your computer is
   already connected, choose it and skip to step 4. Additional folders
   can use the same service.
2. Select **Start setup**. Check the Apive server address and choose
   **Use this server**. If you changed the server API port, select
   **Change** and enter the API address. The default port is 8765.
3. Open a terminal on the computer with access to the folder. If `apive` is not
   already installed there, install it with `uv` (or `apive-collector` if this
   computer only collects for another server):

   ```bash
   uv tool install --python 3.12 apive
   ```

   Select **Continue** and run the command shown for your server. This
   replaces any existing Apive login service and changes the active CLI
   target. The default installation uses the following command.

   ```bash
   apive setup --api-url http://127.0.0.1:8765
   ```

   The service starts at login on macOS or Linux with systemd user
   services. Windows service installation is unsupported. Wait for your
   computer to appear online in the form. Open **Still waiting?** if it
   does not appear.
4. Pick the folder on that computer or enter its path. Review the file
   patterns, computer and folder, then choose **Create source**. Moving an
   existing source to a different computer can remove indexed files
   missing from the new folder on its first sync.
5. When the computer is ready, choose **Sync now** on the Sources page
   or wait for a scheduled sync. Check **Last sync** before searching.

If the computer sleeps, previously indexed content remains available.
When a sync is waiting, choose **Check connection**. Wake the computer,
check that Apive is running (`apive web status` or Docker), then run
`apive daemon status` there. Use `apive daemon start`
if the installed service is stopped. A failed status check can be retried.

Pausing a source leaves the service available to other sources. To stop
the service for all its sources, run `apive daemon stop`. To remove it,
run `apive daemon uninstall`. Removing the device record alone allows a
running service to reconnect. None of these actions deletes the indexed
content.

A checked-out GitHub repository can also be read from GitHub itself: add a
GitHub Repository source and choose **Local sync** in **Where it runs** when
only your computer can reach the repository, then enter its token in the
source's Configure page. The page seals it to that computer, which keeps it in
its keyring; the server never holds it. Every GitHub Repository source of the
same host on that computer uses it, unless you keep a token for one source
alone.

When no target is already configured, `apive setup` prompts for the API URL;
press Enter to accept the local self-hosted default or enter the hosted URL. The
same URL can be supplied non-interactively, after which Cloud setup prompts for
the token:

```bash
apive setup --api-url https://apive.example.com
```

`apive setup` registers a macOS LaunchAgent or Linux systemd user service,
starts it, and waits for the server-observed heartbeat. The API token is stored
in the operating-system keyring rather than in the launchd property list,
systemd unit, or Apive config file. No `sudo`, hand-written service file, or
user cron entry is required.

Setup reads `/.well-known/apive` from the exact origin to discover whether
the service is self-hosted or Cloud and which health/authentication contract it
uses. Custom domains therefore require no client-side DNS allowlist.

The default self-hosted OSS installation uses the local workspace
`local` and requires no Apive API token. Cloud requires an Apive API
token. Both use `/api/v1`. Hosted jobs keep the workspace selected when
the job starts, and subsequent job requests use that workspace.

## Supported file types

The daemon assigns a content type from the file extension and hands over the
file's text. Conversion happens on the server.

| Extension | Content type | Server processing |
| --- | --- | --- |
| `.md`, `.markdown` | `text/markdown` | embedded HTML converted and padded tables trimmed; otherwise unchanged |
| `.txt` | `text/plain` | passthrough |
| `.json` | `application/json` | converted to fenced JSON markdown |
| `.html`, `.htm` | `text/html` | converted to Markdown |

A file over 1 MB, a file that is not UTF-8 and a file the daemon cannot read
fail on their own: the run reports them as failed Documents, keeps what each
one held before, and reads them again on the next run. PDF is not part of this
local text-source contract.

## What a run reads

Every run walks the whole folder once. The walk lists every file the patterns
include, by its path relative to the folder; that list is the Source's scope,
so a file that is deleted, renamed or newly excluded leaves the Source, and a
renamed folder's files are read under their new paths. A directory matching an
exclude pattern that ends in `/**`, such as `.git/**`, is not entered.

A missing folder, or a directory inside it that the daemon cannot list, fails
the run and removes nothing: the Source shows **Finish setup** with the
folder's path until the folder is back.

Each file's time is its last commit time when it is committed without local
changes, and its modification time otherwise.

The daemon uploads a file's text only when the server does not already hold
it for the Source, and the server extracts only files whose content changed,
so an unchanged folder costs a walk and no extraction.

## Sync ownership

The UI's Sync action and the source schedule both create durable server-owned
jobs. Only the Source's execution device leases them; the daemon has no local
profile scheduler or cron configuration.

Every upload and the final processing request carry the leased job id and
attempt count. The server rejects missing, expired or superseded lease
contexts, so an old daemon attempt cannot publish what it read after another
attempt has reclaimed the job. A definitive heartbeat or upload rejection
stops the current attempt at its next progress checkpoint; the same job can
then be reclaimed with a higher attempt number, which reads the folder again.

## Scheduling

Configure the interval in the source's UI. The server owns the next-run time and
creates a local-agent job when the source becomes due. The daemon only needs to
remain running and authenticated; no user crontab or daemon-side schedule is
created.

## Operations

Manage the installed user service through Apive rather than calling
`launchctl` or `systemctl` directly:

```bash
apive daemon status
apive daemon check
apive daemon restart
apive daemon logs --follow
apive daemon stop
apive daemon start
apive daemon uninstall
```

The foreground `apive adapter daemon run` and one-shot
`apive adapter daemon once` commands remain available for development and
diagnosis. Automatic service installation currently supports macOS launchd and
Linux systemd.

On macOS and Windows the daemon's requests to sources follow the computer's
proxy settings: a request goes through the proxy configured for its scheme
unless the proxy exceptions cover its host, by name (`*.local`) or by an IPv4
range (`10.0.0.0/8`) that every address of the host falls in, as a company
server on a VPN does. Proxy environment variables, including `NO_PROXY`, take
precedence over the computer's settings. The daemon's connection to the
Apive server matches an address range only against a host written as an
address.

`apive daemon status` reports native service state, the local daemon PID and
lock, and the server-observed heartbeat for the daemon's stored target and
keyring credential. `apive daemon check` exits nonzero unless all three are
healthy, so installation can be verified without first triggering a source
sync.

Rename, pause, rescope, force-resync, schedule, and delete sources in the UI.
Connection paths and execution ownership remain attached to the saved source,
while project binding controls which project the Source's content belongs to.

The user whose computer runs a Source is its execution owner, because the
Source depends on that computer's files and credentials. Workspace admins can
rename, bind, schedule, pause, or delete the Source, but only its execution
device runs a sync. Another member takes a Source over by choosing one of their
own computers in **Where it runs**.
