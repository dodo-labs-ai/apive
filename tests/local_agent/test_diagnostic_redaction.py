"""Diagnostics shared by live installer output and verification failures."""

import pytest

from apive.local_agent.diagnostic_redaction import DiagnosticRedactor, sanitize_diagnostic_text


def test_index_and_proxy_credentials_in_standalone_diagnostics():
    redactor = DiagnosticRedactor.from_env(
        {
            "UV_DEFAULT_INDEX": "office=https://alice:pass%3Fword@mirror/simple?key=signed%2Fvalue&key=two+words",
            "PIP_INDEX_URL": "https://USERNAME_TOKEN@mirror/simple",
            "https_proxy": "proxyuser:PrOxY%40pw@proxy.example:3128",
        }
    )
    text = (
        "alice pass?word pass%3fword signed%2fvalue signed/value two+words two words\n"
        "USER\x1b[31mNAME_TOKEN\x1b[0m proxyuser PrOxY@pw PrOxY%40pw proxy@pw"
    )
    assert sanitize_diagnostic_text(text, redactor=redactor) == "*** *** *** *** *** *** ***\n*** *** *** *** proxy@pw"


def test_index_config_is_read_once(tmp_path):
    uv, pip = tmp_path / "uv.toml", tmp_path / "pip.conf"
    uv.write_text('[[index]]\ndefault=true\nurl="https://uvuser:uvpass@mirror/simple"')
    pip.write_text("[global]\nindex-url=https://pipuser:pippass@mirror/simple?key=signed")
    redactor = DiagnosticRedactor.from_env({"UV_CONFIG_FILE": str(uv), "PIP_CONFIG_FILE": str(pip)})
    uv.unlink()
    pip.unlink()
    assert redactor.sanitize("uvuser uvpass") == "*** ***"
    assert redactor.sanitize("pipuser pippass signed") == "*** *** ***"


def test_urls_and_relative_pip_retry_targets():
    text = (
        "https://alice:private@mirror.example:8443/simple/?key=unknown#hash\n"
        "Retrying /simple/apive/?token=unknown HTTP/1.1\n"
        "http://name@localhost/simple"
    )
    assert DiagnosticRedactor(set()).sanitize(text) == (
        "https://mirror.example:8443/simple/\nRetrying /simple/apive/ HTTP/1.1\nhttp://localhost/simple"
    )


def test_headers_and_fields_do_not_need_configured_secrets():
    text = (
        "Authorization: Bearer abc\nProxy-Authorization: Basic XYZ==\n"
        "password='two words' token=one secret: two auth=three\nnext"
    )
    assert DiagnosticRedactor(set()).sanitize(text) == (
        "Authorization: ***\nProxy-Authorization: ***\npassword=*** token=*** secret: *** auth=***\nnext"
    )


@pytest.mark.parametrize("token", ["ap", "api", "ive"])
def test_short_tokens_only_match_at_non_alphanumeric_boundaries(token):
    redactor = DiagnosticRedactor.from_env({"PIP_INDEX_URL": f"https://{token}:u@mirror/simple?x=0"})
    text = f"'{token}' _{token}_ {token}2 apive==0.8.0 https://p:u@mirror/simple?x=0"
    assert redactor.sanitize(text) == f"'***' _***_ {token}2 apive==0.8.0 https://mirror/simple"


def test_credentials_matching_labels_leave_structure_for_redaction():
    redactor = DiagnosticRedactor.from_env(
        {
            "UV_DEFAULT_INDEX": "https://token:password@mirror/simple",
            "HTTPS_PROXY": "http://Authorization:https@proxy",
            "PIP_INDEX_URL": "https://apive@mirror/simple",
        }
    )
    text = "token=private password: unknown Authorization: Basic xyz\nhttps://a:b@host/path apive==0.8.0"
    assert redactor.sanitize(text) == "token=*** password: *** Authorization: ***\nhttps://host/path apive==0.8.0"
    assert redactor.sanitize("token password Authorization https apive") == "*** *** *** *** ***"


def test_secret_substrings_do_not_disable_field_and_url_redaction():
    redactor = DiagnosticRedactor({"word", "oken", "thor", "ttps", "https://private/path"})
    text = "password=x token=y Authorization: Basic xyz\nhttps://a:b@host/path https://private/path"
    assert redactor.sanitize(text) == "password=*** token=*** Authorization: ***\nhttps://host/path ***"
