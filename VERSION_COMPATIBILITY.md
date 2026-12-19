# Version compatibility

**Can a user on the last published release still use this change? If they
need an update, what can they actually install?**

## Before editing

Trace one affected user action. Compare the branch base, the deployed
version if known, and the last published release. Include earlier changes
awaiting release. Check the old client against the proposed server and,
when clients can update first, the new client against the old server.

## Decide what changes

| What you find | What to do |
| --- | --- |
| Old clients still work, including when optional data is absent | Keep the contract. Avoid a forced update. |
| Users need a client fix but the format still works | Identify the release that will deliver the fix. Keep the contract. |
| Interpretation requires different device input, or the credential site changes | Advance that source type's acquisition contract and update its fixtures. Check for conflicting changes on the target branch. |
| The required client is unavailable or compatibility is uncertain | Continue local tests. Hold rollout and explain what is missing. |

For added or removed types, account for existing devices and queued work.

## Before handing off

Recheck the final diff. Recommend a patch for a compatible fix or a minor
release for compatible new functionality. Flag any public API break explicitly.
Keep package version edits in the [release PR](docs/releasing-python-distribution.md).
Align packages, images and manifests that ship together. Check bundled plugins
against their own release rules. Never change an already published release.

For device changes, compare the candidate server's per-source contracts with
the **published CLI for the exact version the server advertises**. An editable
checkout can hide a mismatch.

If both report `0.4.0` but use contracts 4 and 3 for the same source,
`apive upgrade` skips installation. The job keeps waiting. The matching CLI
must be available under a new version before server rollout. For a required
device update, verify that the job waits safely, the upgraded daemon reports
the matching contract and the queued sync resumes.

In the PR, summarize **affected users, required version, rollout order and
verification**. Flag unverified steps. One sentence suffices when nothing
changes. Put user-facing upgrade steps in the changelog. A release
recommendation does not authorize publication.
