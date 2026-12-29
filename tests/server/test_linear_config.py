"""The Linear form, normalized provider namespace and issue scope."""

import pytest

from apive import source_types
from apive.genes.contract import validate_source_type
from apive.genes.linear_gene import LinearGene
from apive.genes.toolkit.config import SourceConfigInvalid
from apive.server.admin_api import _validate_source_config
from apive.source_types.descriptor import SOURCE_EXECUTORS
from apive.source_types.linear import DESCRIPTOR, linear_address
from apive.sources.projection_config import canonical_projection_scope, canonical_provider_namespace

CONFIG = {"workspace_slug": "acme", "team_keys": ["ENG"], "api_key": "test-key"}


def test_descriptor_and_setup_copy():
    assert source_types.source_type_descriptor("linear") is DESCRIPTOR
    validate_source_type(DESCRIPTOR)
    assert DESCRIPTOR.gene_class() is LinearGene
    assert DESCRIPTOR.acquisition_contract == 1 and DESCRIPTOR.executors == SOURCE_EXECUTORS
    assert DESCRIPTOR.credential_site_field is None
    schema = LinearGene.config_schema()
    assert [group.purpose for group in schema.groups] == ["connection", "content"]
    assert [field.label for field in schema.fields] == [
        "Workspace URL or slug",
        "Personal API key",
        "Team keys",
        "Projects (optional)",
        "Labels (optional)",
        "Include comments",
        "Include archived issues",
    ]
    assert [field.key for field in schema.fields if field.required] == ["workspace_slug", "api_key", "team_keys"]
    assert [field.default for field in schema.fields[-2:]] == ["true", "false"]
    for text in [*(group.description for group in schema.groups), *(f.help_text for f in schema.fields if f.help_text)]:
        assert text.endswith(".") and not any(word in text.lower() for word in ("please", "successfully", "!"))


@pytest.mark.parametrize(
    "url",
    [
        "http://linear.app/Acme/issue/eng-21",
        "https://LINEAR.APP/acme/issue/ENG-21/title/?x=1#note",
        "https://linear.app/acme/issue/ENG-21/",
    ],
)
def test_issue_address(url):
    assert DESCRIPTOR.normalize_address(url) == "linear/acme/issue/ENG-21"


@pytest.mark.parametrize(
    "url",
    [
        "https://linear.app.example.com/acme/issue/ENG-21",
        "https://linear.app/acme/project/ENG-21",
        "https://linear.app/acme/issue/not-a-key",
        "https://linear.app/acme/issue/ENG-21/more/path",
        "https://a@linear.app/acme/issue/ENG-21",
        "https://linear.app/acme/team/ENG",
    ],
)
def test_other_addresses_do_not_match(url):
    assert linear_address(url) is None


def test_config_check_normalizes_and_canonicalizes_filters():
    config = {
        **CONFIG,
        "base_url": "https://other.example.com",
        "workspace_slug": "https://linear.app/AcMe/issue/ENG-3",
        "team_keys": "ops, Eng, OPS",
        "project_names": ["Zeta ", " Alpha", "Alpha"],
        "labels": "slow, slow",
    }
    original = dict(config)
    _validate_source_config("linear", config)
    assert config["base_url"] == "https://api.linear.app"
    assert canonical_provider_namespace("linear", config) == {"workspace_slug": "acme"}
    assert (
        canonical_projection_scope("linear", config)
        == canonical_projection_scope("linear", original)
        == {
            "team_keys": ["ENG", "OPS"],
            "project_names": ["Alpha", "Zeta"],
            "labels": ["slow"],
            "include_comments": True,
            "include_archived": False,
        }
    )
    assert DESCRIPTOR.config.facts(config) == [
        ("Workspace", "acme"),
        ("Teams", "OPS, ENG"),
        ("Projects", "Zeta, Alpha"),
        ("Labels", "slow"),
    ]
    assert DESCRIPTOR.config.suggested_name(config, {}) == "OPS, ENG"
    assert DESCRIPTOR.config.suggested_name({}, {}) is None


@pytest.mark.parametrize(
    "value",
    [
        "https://bad.example.com/acme",
        "https://linear.app@bad.example.com/acme",
        "https://linear.app/",
        "https://[broken",
        "ftp://linear.app/acme",
        "https:linear.app/acme",
        "https://linear.app//acme",
        "https://linear.app:80/acme",
        "-bad",
        "a_b",
    ],
)
def test_workspace_is_checked_before_normalization(value):
    DESCRIPTOR.config.validate_input(CONFIG, {})
    config = {**CONFIG, "workspace_slug": value}
    with pytest.raises(SourceConfigInvalid) as exc:
        _validate_source_config("linear", config)
    assert [issue.key for issue in exc.value.issues] == ["workspace_slug"]
    assert "base_url" not in config


@pytest.mark.parametrize(
    "field,value",
    [
        ("workspace_slug", ""),
        ("team_keys", []),
        ("team_keys", ["ENG", "a b"]),
        ("team_keys", ["X" * 21]),
        ("team_keys", ["?"]),
        ("api_key", ""),
    ],
)
def test_refusal_names_the_field(field, value):
    with pytest.raises(SourceConfigInvalid) as exc:
        _validate_source_config("linear", {**CONFIG, field: value})
    assert [issue.key for issue in exc.value.issues] == [field]


def test_stored_secret_and_replacement():
    _validate_source_config(
        "linear", {"workspace_slug": "acme", "team_keys": ["X_1-Y"]}, existing_config={"api_key_encrypted": "saved"}
    )
    assert DESCRIPTOR.config.credentials_changed({"api_key": "new"}, CONFIG)
    assert not DESCRIPTOR.config.credentials_changed({"api_key": " "}, CONFIG)
    assert not DESCRIPTOR.config.credentials_changed(CONFIG, CONFIG)


def test_saved_source_keeps_the_fixed_origin_and_redacts_the_key(monkeypatch, tmp_path):
    import json
    import sqlite3

    from fastapi.testclient import TestClient

    from apive.server.admin_api import create_admin_app
    from tests.test_startup_runtime import TEST_SOURCE_KEY, _config, _project_binding

    monkeypatch.setenv("APIVE_SECRET_KEY", TEST_SOURCE_KEY)
    cfg = _config(tmp_path)
    with TestClient(create_admin_app(config=cfg)) as client:
        created = client.post(
            "/api/v1/sources",
            json={
                "type": "linear",
                "name": "Gateway",
                "access_policy": "private",
                "project_binding": _project_binding(),
                "config": {**CONFIG, "workspace_slug": "https://linear.app/AcMe/", "team_keys": ["eng", "ENG"]},
            },
        )
        assert created.status_code == 200, created.text
        sources = client.get("/api/v1/sources")
        source_id = created.json()["id"]
    with sqlite3.connect(cfg.storage.db_path) as conn:
        stored = json.loads(conn.execute("SELECT config FROM sources WHERE id = ?", (source_id,)).fetchone()[0])
    assert "api_key" not in stored and stored["api_key_encrypted"] != CONFIG["api_key"]
    assert stored["workspace_slug"] == "acme" and stored["team_keys"] == ["ENG"]
    assert stored["base_url"] == "https://api.linear.app"
    shown = next(row["config"] for row in sources.json()["data"] if row["id"] == source_id)
    assert shown["api_key_configured"] and "api_key_encrypted" not in shown
    assert CONFIG["api_key"] not in sources.text
