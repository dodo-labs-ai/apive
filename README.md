# MemForge is now Apive

`memforge-ai` was the Python package of MemForge. The project is now
**Apive**, published as [`apive`](https://pypi.org/project/apive/), and this
package gets no more releases.

This last release only installs `apive`. Install it directly instead:

```bash
pip install apive        # or: uv tool install apive
```

The command is now `apive`, and the settings use `APIVE_*` variables and
`~/.apive`. Move your data once as
[Moving from MemForge to Apive](https://github.com/dodo-labs-ai/apive/blob/main/docs/migrating-from-memforge.md)
describes, then remove this package with `pip uninstall memforge-ai`.

Source: [github.com/dodo-labs-ai/apive](https://github.com/dodo-labs-ai/apive).
