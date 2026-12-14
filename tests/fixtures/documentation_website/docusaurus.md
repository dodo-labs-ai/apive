# Release checklist

Every release follows this checklist.

## Before the release

> **Tip**
>
> Tag the release `vX.Y.Z` before you build.

> **Danger:** Never skip the smoke test
>
> A release without smoke evidence is rolled back.

> **npm**
>
> ```bash
> npm run release
> npm run smoke
> ```

> **Yarn**
>
> ```bash
> yarn release
> ```
