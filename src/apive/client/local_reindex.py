"""Rebuild through the process that owns the local vector store."""

import re
import time

import click
import httpx

from apive.config import AppConfig
from apive.storage.recovery_points import RecoveryPoints


def delegate_reindex(config: AppConfig, *, drop_earlier_vectors: bool, keep_previous_index: bool) -> bool:
    probe = RecoveryPoints.for_config(config).lock().probe()
    if not probe.locked_exclusively and not probe.locked_shared:
        return False
    owner = probe.owner or {}
    url = owner.get("url")
    if (
        not probe.locked_exclusively
        or owner.get("role") not in {"web", "api"}
        or not isinstance(url, str)
        or not re.fullmatch(r"http://(?:127\.0\.0\.1|\[::1\]):[0-9]{1,5}", url)
    ):
        raise click.ClickException("Another Apive process has the data open. Stop it before rebuilding.")
    endpoint = "/api/v1/models/embedding/reindex"
    try:
        with httpx.Client(base_url=url, trust_env=False, timeout=120) as client:
            client.get("/api/v1/health", timeout=5).raise_for_status()
            response = client.post(
                endpoint,
                params={
                    "drop_earlier_vectors": drop_earlier_vectors,
                    "keep_previous_index": keep_previous_index,
                },
            )
            identity = None
            while True:
                if response.is_error:
                    detail = response.json().get("detail")
                    raise click.ClickException(
                        str(detail.get("message", detail) if isinstance(detail, dict) else detail)
                    )
                job = response.raise_for_status().json()["reindex"]
                current = job["fingerprint"], job["started_at"]
                if identity and identity != current:
                    raise click.ClickException("The rebuild changed. Run apive reindex --check.")
                identity = current
                if job["state"] == "succeeded":
                    click.echo("The index was rebuilt.")
                    return True
                if job["state"] != "running":
                    raise click.ClickException(f"The rebuild failed ({job.get('error_code')}).")
                click.echo(f"{job['items_indexed']}/{job.get('items_total') or '?'} items embedded")
                time.sleep(1)
                response = client.get(endpoint)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise click.ClickException(f"Cannot confirm the rebuild at {url}. Check apive web status.") from exc
