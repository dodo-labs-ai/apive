# Backups

## Schedule

Backups run nightly at 02:00 UTC.

> **Note**
>
> Restores are tested every quarter.

> **Warning:** Retention
>
> Backups older than 35 days are deleted.

```bash
backup run --all
backup verify
```

```mermaid
graph TD;
    Snapshot-->Verify;
```
