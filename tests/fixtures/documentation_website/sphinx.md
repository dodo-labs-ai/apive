# config — Service configuration

The `config` module reads the service's settings.

> **Note**
>
> Settings are read once, at start.

> **See also**
>
> [Deploying the service](https://docs.example.test/handbook/guides/page/deploy.html)

```python3
>>> import config
>>> config.load("service.toml")
```

Changed in version 3.2: Paths may be relative.
