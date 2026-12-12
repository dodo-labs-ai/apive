# Deploy the service

Deploys run from the release branch every Tuesday.

> **Warning:** Freeze window
>
> No deploys run during the **quarter-end freeze**.

> **Note**
>
> Rollbacks use the previous image tag.

## Configuration

> **Staging**
>
> ```yaml
> replicas: 2
> ```

> **Production**
>
> ```yaml
> replicas: 6
> ```

## Flow

```mermaid
graph LR
  A[Build] --> B[Deploy];
```

![Deploy pipeline](https://docs.example.test/handbook/guides/img/pipeline.png)

<table><thead><tr><th colspan="2">Environment</th></tr></thead><tbody><tr><td>staging</td><td>eu-1</td></tr></tbody></table>

| Step  | Owner |
| ----- | ----- |
| Build | CI    |
