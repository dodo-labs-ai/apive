"""Redaction at the boundary between subprocess diagnostics and user output."""

from io import StringIO

import pytest

from apive.local_agent import diagnostic_redaction as redaction
from apive.local_agent.upgrade import _Diagnostics, _installer_lines


def test_decoded_secret_is_masked_before_query_removal(monkeypatch):
    monkeypatch.setenv(
        "UV_DEFAULT_INDEX", "private=https://name:CANARY%3Fpart@mirror.example/simple?key=CANARY%2Bvalue"
    )
    text = redaction.sanitize_diagnostic_text("credentials name CANARY?part CANARY%3Fpart CANARY+value")
    assert "CANARY" not in text and "name" not in text


def test_streaming_holds_only_possible_credentials():
    def lines():
        yield "Downloading files\n"
        yield "failed XSEC\n"
        yield "RET_TOKEN\n"
        for _ in range(1000):
            yield "SECR\n"
            yield "ET_TOKEN other output SECR\n"
            yield "ET_TOKEN done\n"

    safe = redaction.sanitized_diagnostic_lines(lines(), ("XSECURE", "SECRET_TOKEN"))
    assert next(safe) == "Downloading files\n"
    chunks = list(safe)
    assert max(map(len, chunks)) < 100
    assert "SEC" not in "".join(chunks) and "TOKEN" not in "".join(chunks)
    assert "".join(chunks).count("other output") == 1000


def test_scheme_like_token_does_not_expose_short_url_credentials():
    safe = redaction.sanitize_diagnostic_text("https https://p:u@mirror/simple?x=0", extra_secrets=("https",))
    assert safe == "*** https://mirror/simple"


def test_url_and_space_valued_secrets_across_flush_boundaries():
    for encoded, decoded in [
        ("https%3A%2F%2Fprivate.example%2Fsecret-url", "https://private.example/secret-url"),
        ("SECRET+TOKEN", "SECRET TOKEN"),
    ]:
        env = {"UV_DEFAULT_INDEX": f"https://mirror/simple?redirect={encoded}"}
        tokens = redaction.diagnostic_secrets(env)
        assert decoded in tokens and encoded in tokens
        diagnostic = f"{decoded} 1234567 S\n{encoded}\n"
        assert redaction.sanitize_diagnostic_text(diagnostic, extra_secrets=tokens) == "*** 1234567 S\n***\n"


@pytest.mark.parametrize("auth", ["abc", "u:abc", "u:xy"])
def test_short_standalone_tokens_and_word_boundaries(auth):
    token = auth.split(":")[-1]
    secrets = redaction.diagnostic_secrets({"PIP_INDEX_URL": f"https://{auth}@mirror/simple"})
    text = f"auth failed for {token} {token} {token}def apive==0.8.0"
    assert redaction.sanitize_diagnostic_text(text, extra_secrets=secrets) == (
        f"auth failed for *** *** {token}def apive==0.8.0"
    )


@pytest.mark.parametrize("field", ["token", "password", "passwd", "secret", "api_key", "auth", "user", "username"])
def test_single_character_credentials_in_context(field):
    text = (
        f"{field}=p 'p' [u] \"p\" https://p:u@mirror/simple?x=0 /simple?x=0 apive==0.8.0\n"
        "Authorization: Bearer p\nProxy-Authorization: Basic u\n"
    )
    assert redaction.sanitize_diagnostic_text(text, extra_secrets=("p", "u", "0")) == (
        f"{field}=*** '***' [***] \"***\" https://mirror/simple /simple apive==0.8.0\n"
        "Authorization: ***\nProxy-Authorization: ***\n"
    )


@pytest.mark.parametrize("marker", ["\n", "\r\n", "\\\n", "↩\r\n", "↪\n", " \t \r\n", " \\ \r\n"])
@pytest.mark.parametrize(
    "secret,left,right",
    [
        ("abc", "a", "bc"),
        ("xy", "x", "y"),
        ("SECRET_TOKEN", "SECR", "ET_TOKEN"),
        ("part1 part2", "part1", "part2"),
    ],
)
def test_soft_wraps_in_streamed_and_captured_diagnostics(marker, secret, left, right):
    lines = [f"failed {left}{marker}", f"  {right} denied\n"]
    expected = "failed *** denied\n"
    assert "".join(redaction.sanitized_diagnostic_lines(lines, (secret,))) == expected
    assert redaction.sanitize_diagnostic_text("".join(lines), extra_secrets=(secret,)) == expected


@pytest.mark.parametrize("end", [[], [redaction.OmittedLine(), "next\n"]])
@pytest.mark.parametrize("fragment", ["SECR", "SECRET_\\\r\n", "token=S", "https://S", "password=SE"])
def test_interrupted_secret_before_eof_or_omitted_line(end, fragment):
    output = "".join(redaction.sanitized_diagnostic_lines([fragment, *end], ("SECRET_TOKEN",)))
    assert "S" not in output and "***" in output
    if end:
        assert output.endswith("[long installer line omitted]\nnext\n")


def test_secret_matching_a_label_does_not_disable_context_masking():
    text = "token=p\nAuthorization: Bearer zzzz A\nauth failed for p\nBearer p\n"
    result = redaction.sanitize_diagnostic_text(text, extra_secrets=("token", "Authorization", "p", "ABCDXXX"))
    assert result == "token=***\nAuthorization: ***\nauth failed for ***\nBearer ***\n"


def test_decoded_credential_is_masked_before_auth_context():
    assert (
        redaction.sanitize_diagnostic_text("auth failed for part1\npart2", extra_secrets=("part1 part2",))
        == "auth failed for ***"
    )


def test_complete_secret_with_repeated_prefix_at_eof():
    tokens = redaction.diagnostic_secrets({"https_proxy": "operator:abcdefabc@proxy.example:3128"})
    assert "abcdefabc" in tokens
    assert redaction.sanitize_diagnostic_text("failed abcdefabc", extra_secrets=tokens) == "failed ***"


@pytest.mark.parametrize("marker", ["│", "┃", "┆", "┊", "└─", "├─", "╰─", "|", ">", "\\", "↩", "↪"])
def test_decorated_wraps_and_blank_lines(marker):
    diagnostic = f"Retry CAN\x1b[31mARY\x1b[0m {marker}\r\n \n{marker} \n  {marker} PASSWORD failed"
    assert redaction.sanitize_diagnostic_text(diagnostic, extra_secrets=("CANARYPASSWORD",)) == "Retry *** failed"


@pytest.mark.parametrize("field", ["password", "passwd", "token", "secret", "auth"])
def test_single_character_whitespace_fields(field):
    value = f"{field} p apive==0.8.0"
    assert redaction.sanitize_diagnostic_text(value, extra_secrets=("p",)) == f"{field} *** apive==0.8.0"


def test_percent_escape_case_is_independent_of_password_case():
    raw = "CANARY%2fPASS%3aword CANARY%2\n│fPASS%3Aword canary%2FPASS%3Aword"
    result = redaction.sanitize_diagnostic_text(raw, extra_secrets=("CANARY%2FPASS%3Aword",))
    assert result == "*** *** canary%2FPASS%3Aword"


def test_wrap_interrupts_lowercase_escape_and_short_value_precedes_punctuation():
    assert (
        redaction.sanitize_diagnostic_text(
            "CANARY%a\n│ fVICTIM password p. auth p:", extra_secrets=("CANARY%AFVICTIM", "p")
        )
        == "*** password ***. auth ***:"
    )


@pytest.mark.parametrize("marker", ["╰─▶", "└─▶", "├─▶", "▶", "▸"])
def test_complete_continuation_marker(marker):
    output = redaction.sanitize_diagnostic_text(
        f"password CA\n  {marker} NARYPASSWORD", extra_secrets=("CANARYPASSWORD",)
    )
    assert output == "password ***"


@pytest.mark.parametrize("field", ["password ", "passwd ", "token ", "secret ", "auth ", "https://user:", "?key="])
@pytest.mark.parametrize("fragment", ["C", "CA"])
@pytest.mark.parametrize("end", ["", "\nunrelated"])
def test_incomplete_credential_in_context(field, fragment, end):
    output = redaction.sanitize_diagnostic_text(field + fragment + end, extra_secrets=("CANARYPASSWORD",))
    assert fragment not in output
    assert output.endswith(end)


@pytest.mark.parametrize("literal", ["|", ">", "\\"])
@pytest.mark.parametrize("wrap", ["\n{}", "{}\n", "\n  {}", "\n  ╰─▶ {}"])
def test_literal_continuation_takes_priority_over_decoration(literal, wrap):
    diagnostic = f"password CA{wrap.format(literal)}NARYPASSWORD"
    secrets = (f"CA{literal}NARYPASSWORD",)
    assert redaction.sanitize_diagnostic_text(diagnostic, extra_secrets=secrets) == "password ***"


def test_omitted_suffix_is_never_printed_even_across_multiple_breaks():
    lines = [redaction.OmittedLine("hidden-C"), "AN\n", "  ╰─▶ ARYPASSWORD denied\n"]
    result = redaction.sanitized_diagnostic_lines(lines, ("CANARYPASSWORD",))
    assert "".join(result) == "[long installer line omitted]\n*** denied\n"


@pytest.mark.parametrize("secret", ["CANARYPASSWORD", "|CANARYPASSWORD", "CA||NARYPASSWORD", "CA|NARY PASSWORD"])
@pytest.mark.parametrize(
    "wrap", ["\n", "\n  ", "\n  | ", "\\\n", "\n  ╰─▶ ", "\x1b[38;2;255;255;255m\r\n  └─▶ \x1b[0m"]
)
@pytest.mark.parametrize("oversized", [False, True])
def test_every_secret_split(secret, wrap, oversized):
    for split in range(1, len(secret)):
        prefix = "x" * 8192 if oversized else "password "
        text = prefix + secret[:split] + wrap + secret[split:] + " denied\n"
        lines = _installer_lines(StringIO(text), _Diagnostics(), len(secret))
        streamed = "".join(redaction.sanitized_diagnostic_lines(lines, (secret,)))
        expected = ("[long installer line omitted]\n" if oversized else prefix) + "*** denied\n"
        assert streamed == expected, (secret, split, wrap)
        captured = redaction.sanitize_diagnostic_text(text, extra_secrets=(secret,))
        assert captured in (expected, prefix + "*** denied\n"), (secret, split, wrap)


_COLOR = "\x1b[38;2;255;255;255m"


@pytest.mark.parametrize(
    "encoded,text",
    [
        ("%7CCANARYPASSWORD", "|\nCANARYPASSWORD"),
        ("CA%7C%7CNARYPASSWORD", "CA|\n  |NARYPASSWORD"),
        ("CANARYPASSWORD", "x" * 8192 + "C" + _COLOR + "\nANARYPASSWORD"),
    ],
    ids=["leading-pipe", "two-pipes", "oversized-color"],
)
def test_index_credentials_at_wrap_boundaries(encoded, text):
    secrets = redaction.diagnostic_secrets({"PIP_INDEX_URL": f"https://user:{encoded}@mirror/simple"})
    lines = _installer_lines(StringIO(text), _Diagnostics(), max(map(len, secrets)))
    output = "".join(redaction.sanitized_diagnostic_lines(lines, secrets))
    assert output == ("[long installer line omitted]\n***" if len(text) > 8192 else "***")
    expected = ("x" * 8192 if len(text) > 8192 else "") + "***"
    assert redaction.sanitize_diagnostic_text(text, extra_secrets=secrets) == expected


@pytest.mark.parametrize("split", range(1, len(_COLOR)))
def test_color_escape_split_across_oversized_chunks(split):
    text = "x" * (16384 - split - 1) + "C" + _COLOR + "\nANARYPASSWORD denied"
    lines = _installer_lines(StringIO(text), _Diagnostics(), len("CANARYPASSWORD"))
    output = "".join(redaction.sanitized_diagnostic_lines(lines, ("CANARYPASSWORD",)))
    assert output == "[long installer line omitted]\n*** denied"


def test_overlapping_original_spans_are_redacted_once():
    text = "before ABC\nDEFG after"
    assert redaction.sanitize_diagnostic_text(text, extra_secrets=("ABCDE", "DEFG")) == "before *** after"


def test_repeated_possible_prefixes_do_not_delay_resolved_lines():
    lines = iter(["x\n"] * 5000)
    safe = redaction.sanitized_diagnostic_lines(lines, ("xyz1",))
    assert next(safe) == "x\n"
    assert "".join(safe) == "x\n" * 4999


@pytest.mark.parametrize("token", ["||", "||CANARY", "CANARY||"])
def test_repeated_literal_marker_at_either_margin(token):
    for i in range(1, len(token)):
        text = f"password {token[:i]}\n  ╰─▶ {token[i:]} denied"
        assert redaction.sanitize_diagnostic_text(text, extra_secrets=(token,)) == "password *** denied"
