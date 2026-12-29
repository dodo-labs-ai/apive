"""Configuration checks at the admin boundary, before and after URL normalization."""

import pytest

from apive import source_types
from apive.genes.contract import validate_source_type
from apive.genes.toolkit.config import SourceConfigInvalid
from apive.server.admin_api import _validate_source_config
from apive.source_types.feishu import DESCRIPTOR, feishu_address
from apive.sources.projection_config import canonical_projection_scope, canonical_provider_namespace
from tests.contracts.document_fakes.feishu import CONFIG


def test_descriptor_and_namespace():
    assert source_types.source_type_descriptor("feishu") is DESCRIPTOR
    validate_source_type(DESCRIPTOR)
    assert DESCRIPTOR.acquisition_contract == 1
    assert DESCRIPTOR.executors == {"server", "device"}
    assert DESCRIPTOR.credential_site_field is None
    assert canonical_provider_namespace("feishu", CONFIG) == {"edition": "feishu", "app_id": "cli_example"}
    policy = DESCRIPTOR.config
    assert policy.credentials_changed({"app_secret": "other"}, CONFIG)
    assert not policy.credentials_changed({}, CONFIG)
    assert policy.suggested_name(CONFIG, CONFIG) == "Feishu Wiki 123"
    assert policy.suggested_name({"wiki_nodes": 123}, {}) is None
    assert "sample" not in str(policy.facts(CONFIG))


@pytest.mark.parametrize("edition,host", [("feishu", "open.feishu.cn"), ("lark", "open.larksuite.com")])
def test_normalization_retains_case_and_never_infers_edition(edition, host):
    config = dict(
        CONFIG,
        edition=edition,
        base_url="https://example.com",
        wiki_spaces=["https://team.larkoffice.com/wiki/space/123?x=1", "123"],
        wiki_nodes=["abC", "https://team.larkoffice.com/wiki/AbC#here", "abC"],
    )
    scope = {"wiki_spaces": ["123"], "wiki_nodes": ["AbC", "abC"]}
    assert canonical_projection_scope("feishu", config) == scope
    _validate_source_config("feishu", config)
    assert config["base_url"] == f"https://{host}"
    assert config["wiki_spaces"] == ["123"] and config["wiki_nodes"] == ["abC", "AbC"]
    assert canonical_projection_scope("feishu", config) == scope


@pytest.mark.parametrize(
    "field,value",
    [
        ("wiki_nodes", ["https://org.larksuite.com/wiki/AbC"]),
        ("wiki_nodes", ["https://org.feishu.cn/docx/AbC"]),
        ("wiki_nodes", ["https://org.feishu.cn.example.com/wiki/AbC"]),
        ("wiki_nodes", ["https://evil@org.feishu.cn/wiki/AbC"]),
        ("wiki_nodes", ["https://[broken/wiki/AbC"]),
        ("wiki_nodes", ["https://org.feishu.cn/wiki/space/123"]),
        ("wiki_nodes", ["http://org.feishu.cn/wiki/AbC"]),
        ("wiki_nodes", [None]),
        ("wiki_nodes", {"id": 2}),
        ("wiki_spaces", ["bad id"]),
        ("wiki_spaces", []),
        ("edition", " LARK "),
        ("edition", None),
        ("app_id", "abc"),
        ("app_secret", ""),
    ],
)
def test_invalid_input_names_the_field(field, value):
    config = {**CONFIG, field: value}
    with pytest.raises(SourceConfigInvalid) as error:
        _validate_source_config("feishu", config)
    assert error.value.issues[0].key == field


def test_lark_rejects_a_feishu_space_before_stripping_the_host():
    url = "https://org.feishu.cn/wiki/space/123"
    config = {**CONFIG, "edition": "lark", "wiki_spaces": [url]}
    with pytest.raises(SourceConfigInvalid, match="region"):
        _validate_source_config("feishu", config)
    assert config["wiki_spaces"] == [url]


@pytest.mark.parametrize("domain", ["feishu.cn", "larkoffice.com", "larksuite.com"])
def test_wiki_address(domain):
    url = f"https://team.{domain}/wiki/AbC1/?from=share#x"
    assert feishu_address(url) == "feishu/wiki/AbC1"
    assert source_types.address_key("feishu", url) == "feishu:feishu/wiki/AbC1"
    assert feishu_address(url.replace("/wiki/", "/docx/")) is None
    assert feishu_address(url.replace("/wiki/", "/wiki/space/")) is None
