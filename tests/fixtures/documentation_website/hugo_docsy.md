# On-call rotation

Who answers pages, and when.

## Hand-over

The rotation hands over on Monday at 09:00.

> **Warning:** Escalation
>
> Page the secondary after 15 minutes.

> **Pager**
>
> ```shell
> pager ack --incident $ID
> ```

> **Phone**
>
> Call the bridge number.

```mermaid
sequenceDiagram
  Pager->>Primary: page
  Primary-->>Pager: ack
```
