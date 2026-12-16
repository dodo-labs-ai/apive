"""The canonical Markdown contract, through the shared converter and the Confluence and Jira subclasses."""

from __future__ import annotations

import html as html_lib
import json
import re
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from markdown_it import MarkdownIt

from apive.pipeline.canonical_markdown import canonicalize_markdown, converting_document, to_canonical_markdown
from apive.source_adapters.confluence_markdown import MentionedPerson, confluence_markdown, mentioned_people
from apive.source_adapters.jira_markdown import jira_markdown

FIXTURES = json.loads((Path(__file__).parents[1] / "fixtures" / "native_text_v1_contract.json").read_text())["cases"]
_md = MarkdownIt("commonmark", {"html": True}).enable("table")


def _html_in(markdown: str) -> list[str]:
    tokens = _md.parse(markdown)
    return [t.content for t in tokens if t.type == "html_block"] + [
        c.content for t in tokens if t.children for c in t.children if c.type == "html_inline"
    ]


@pytest.mark.parametrize("html, markdown", [
    ('<h2>Scope</h2><p>Only <span style="color:red">after</span> approval.</p>', "## Scope\n\nOnly after approval."),
    ('<ol start="4"><li>Stop</li><li>Update<ul><li>Notify</li></ul></li></ol>', "4. Stop\n5. Update\n   - Notify"),
    ('<pre class="language-python">if ok:\n    run()</pre>', "```python\nif ok:\n    run()\n```"),
    ('<pre><code class="lang-sql">select 1</code></pre>', "```sql\nselect 1\n```"),
    ('<ul><li><input type="checkbox" checked> Done</li><li><input type="checkbox"> Open</li></ul>',
     "- [x] Done\n- [ ] Open"),
    ('<dl><dt>Cedar</dt><dd>US payroll</dd></dl>', "**Cedar**\nUS payroll"),
    ('<p><a href="https://x.test" title="https://x.test">https://x.test</a> and '
     '<a href="https://y.test" title="Guide">Guide</a> and <a href="https://z.test" title="Older">Rules</a></p>',
     'https://x.test and [Guide](https://y.test) and [Rules](https://z.test "Older")'),
    ('<p>Type &lt;tag&gt; and &lt;/b&gt; literally.</p>', r"Type \<tag> and \</b> literally."),
    ('<p>Visible</p><script>hide()</script><style>p{}</style><!-- note -->', "Visible"),
    ('<p><img src="flow.png" alt="Approval flow"></p>', "![Approval flow](flow.png)"),
    ('<p>a b​c</p>', "a bc"),
])
def test_html_converts_under_the_contract(html, markdown):
    assert to_canonical_markdown(html) == markdown


def test_a_table_is_one_pipe_table_with_spans_repeated_and_cells_trimmed():
    html = ('<table><caption>US only</caption><tr><th rowspan="2">Scope</th><th colspan="2">Approval</th></tr>'
            '<tr><td>Sandbox</td><td>  Small Box  </td></tr>'
            '<tr><td>Visibility</td><td><ul><li>Yes</li><li>No</li></ul></td><td><pre>x | y</pre></td></tr></table>')
    assert to_canonical_markdown(html) == (
        "US only\n\n"
        "| Scope | Approval | Approval |\n| --- | --- | --- |\n"
        "| Scope | Sandbox | Small Box |\n| Visibility | Yes; No | `x \\| y` |"
    )


def test_a_table_without_a_header_row_takes_its_first_row_as_the_header():
    assert to_canonical_markdown("<table><tr><td>a</td><td>b</td></tr><tr><td>c</td></tr></table>") == (
        "| a | b |\n| --- | --- |\n| c | |"
    )


def test_markdown_that_is_already_canonical_is_returned_unchanged():
    text = "# Title  \n\nLine with hard break  \nnext\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n"
    assert canonicalize_markdown(text) is text


def test_markdown_html_and_padded_tables_are_brought_to_canonical_form():
    text = (
        "# Approval\n\nRuns need <b>two</b> approvers.\n\n"
        "| Code      | Rule          |\n|-----------|---------------|\n| A7        | Two<br>approvers |\n\n"
        "<details><summary>Exceptions</summary>\n\nNone.\n\n</details>\n\n"
        "```html\n<keep>\n```\n"
    )
    assert canonicalize_markdown(text) == (
        "# Approval\n\nRuns need **two** approvers.\n\n"
        "| Code | Rule |\n| --- | --- |\n| A7 | Two approvers |\n\n"
        "> **Exceptions**\n>\n> None.\n\n"
        "```html\n<keep>\n```\n"
    )


def _words(text: str) -> set[str]:
    return set(re.findall(r"[A-Za-z0-9]{3,}", text))


@pytest.mark.parametrize("case", FIXTURES, ids=lambda case: case["source"])
def test_every_fixture_converts_without_html_and_keeps_its_authored_words(case):
    convert = confluence_markdown if case["source"] == "confluence" else jira_markdown
    try:
        markdown = convert(case["input"])
    except ValueError:
        # Confluence storage that is not well formed is rejected as a whole.
        assert case["source"] == "confluence"
        return
    assert not _html_in(markdown)
    authored = " ".join(BeautifulSoup(case["input"], "html.parser").find_all(string=True))
    # A status macro's colour is presentation, declared as dropped.
    assert _words(authored) - _words(markdown) <= {"Red", "Green"}


# -- Confluence storage --------------------------------------------------------


@pytest.mark.parametrize("storage, markdown", [
    ('<ac:structured-macro ac:name="info"><ac:parameter ac:name="title">Cutoff</ac:parameter>'
     '<ac:rich-text-body><p>Runs close on Friday.</p></ac:rich-text-body></ac:structured-macro>',
     "> **Info:** Cutoff\n>\n> Runs close on Friday."),
    ('<ac:structured-macro ac:name="warning"><ac:rich-text-body><p>Never rerun.</p></ac:rich-text-body>'
     '</ac:structured-macro>', "> **Warning**\n>\n> Never rerun."),
    ('<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">xml</ac:parameter>'
     '<ac:plain-text-body><![CDATA[<rule>&amp;</rule>]]></ac:plain-text-body></ac:structured-macro>',
     "```xml\n<rule>&amp;</rule>\n```"),
    ('<ac:structured-macro ac:name="expand"><ac:parameter ac:name="title">Details</ac:parameter>'
     '<ac:rich-text-body><p>Hidden rule.</p></ac:rich-text-body></ac:structured-macro>',
     "> **Details**\n>\n> Hidden rule."),
    ('<p>State: <ac:structured-macro ac:name="status"><ac:parameter ac:name="title">Done</ac:parameter>'
     '<ac:parameter ac:name="colour">Green</ac:parameter></ac:structured-macro></p>', "State: [Done]"),
    ('<ac:structured-macro ac:name="toc"><ac:parameter ac:name="minLevel">2</ac:parameter></ac:structured-macro>',
     "*[toc: minLevel=2]*"),
    ('<ac:structured-macro ac:name="vendor-box"><ac:parameter ac:name="mode">strict</ac:parameter>'
     '<ac:rich-text-body><p>Applies to A7.</p></ac:rich-text-body></ac:structured-macro>',
     "> *[vendor-box: mode=strict]*\n>\n> Applies to A7."),
    ('<ac:task-list><ac:task><ac:task-id>1</ac:task-id><ac:task-status>complete</ac:task-status>'
     '<ac:task-body>Ship A7</ac:task-body></ac:task><ac:task><ac:task-id>2</ac:task-id>'
     '<ac:task-status>incomplete</ac:task-status><ac:task-body>Notify finance</ac:task-body></ac:task></ac:task-list>',
     "- [x] Ship A7\n- [ ] Notify finance"),
    ('<p>Ask <ac:link><ri:user ri:account-id="5b1"/></ac:link> about '
     '<ac:link><ri:page ri:content-title="Payroll rules"/></ac:link> and '
     '<ac:link><ri:attachment ri:filename="plan.pdf"/></ac:link>.</p>',
     "Ask @user:5b1 about page: Payroll rules and [attachment: plan.pdf]."),
    ('<p><ac:image ac:alt="Flow"><ri:attachment ri:filename="flow.png"/></ac:image>'
     '<ac:emoticon ac:name="tick" ac:emoji-fallback="✅"/></p>', "![Flow](flow.png)✅"),
    ('<ac:layout><ac:layout-section ac:type="two_equal"><ac:layout-cell><p>Left.</p></ac:layout-cell>'
     '<ac:layout-cell><p><ac:placeholder>Type here</ac:placeholder>Right.</p></ac:layout-cell>'
     '</ac:layout-section></ac:layout>', "Left.\n\nRight."),
    ('<ac:image><ri:attachment ri:filename="flow.png"/><ac:caption><p>Payment flow</p></ac:caption></ac:image>',
     "![flow.png](flow.png) Payment flow"),
    ('<ac:task-list><ac:task><ac:task-id>1</ac:task-id><ac:task-status>incomplete</ac:task-status>'
     '<ac:task-body>Parent</ac:task-body><ac:task-list><ac:task><ac:task-id>2</ac:task-id>'
     '<ac:task-status>complete</ac:task-status><ac:task-body>Child</ac:task-body></ac:task></ac:task-list>'
     '</ac:task></ac:task-list>', "- [ ] Parent\n  - [x] Child"),
])
def test_confluence_storage_converts_under_the_contract(storage, markdown):
    assert confluence_markdown(storage) == markdown


@pytest.mark.parametrize("storage, markdown", [
    ("<p>unclosed", "Safe rule.\n\nunclosed"),
    ("<p><em>crossed</p></em>", "Safe rule.\n\n*crossed*"),
    ("<p>&undefined;</p>", "Safe rule.\n\n&undefined"),
    ('<p a="1" a="2">Twice</p>', "Safe rule.\n\nTwice"),
])
def test_confluence_storage_that_is_not_well_formed_reads_as_a_browser_reads_it(storage, markdown):
    assert confluence_markdown("<p>Safe rule.</p>" + storage) == markdown


# -- Fail safe -----------------------------------------------------------------

_DEEP = "<div>" * 3000 + "Deep rule." + "</div>" * 3000


@pytest.mark.parametrize("html, markdown", [
    (_DEEP, "Deep rule."),
    ('<iframe src="https://video.example.test/42" title="Rollout demo"></iframe>',
     "[iframe: Rollout demo](https://video.example.test/42)"),
    ('<video controls><source src="clip.mp4"></video>', "[video](clip.mp4)"),
    ("<button>Approve now</button>", "Approve now"),
    ('<input value="Default 42">', "Default 42"),
    ('<abbr title="Payroll run">PR</abbr> closes.', "PR (Payroll run) closes."),
    ('<p>Due <time datetime="2026-05-01">May 1st</time>.</p>', "Due May 1st (2026-05-01)."),
    ('<emoji alt="👍">thumbs up</emoji> agreed', "👍 agreed"),
])
def test_html_converts_without_failing_or_losing_text(html, markdown):
    assert to_canonical_markdown(html) == markdown


def test_an_element_the_converter_cannot_read_falls_back_alone(caplog):
    with converting_document("src-1/page-9"):
        html = to_canonical_markdown('<h2>Scope</h2><p>Only <a href="https://e.test">after</a> approval.</p>' + _DEEP)
        markdown = canonicalize_markdown("Intro.\n\n" + _DEEP + "\n\nOutro.\n")
    assert html == "## Scope\n\nOnly [after](https://e.test) approval.\n\nDeep rule."
    assert markdown == "Intro.\n\nDeep rule.\n\nOutro.\n"
    assert "canonical Markdown of src-1/page-9 fell back: plain text for <div>" in caplog.text
    assert "line 3: plain text for <div>" in caplog.text


def test_a_wrapper_around_an_unreadable_element_keeps_the_rest_of_the_page(monkeypatch):
    from apive.source_adapters.confluence_markdown import ConfluenceConverter

    monkeypatch.setattr(ConfluenceConverter, "convert_mark", lambda self, el, text, parent_tags: "", raising=False)
    storage = ('<ac:layout><ac:layout-section><ac:layout-cell><h1>Title</h1><ul><li>one</li><li>two</li></ul>'
               '</ac:layout-cell><ac:layout-cell><p>Some <mark>marked</mark> text</p></ac:layout-cell>'
               '</ac:layout-section></ac:layout>')
    assert confluence_markdown(storage) == "# Title\n\n- one\n- two\n\nSome marked text"


def test_a_conversion_that_would_drop_text_keeps_it(monkeypatch, caplog):
    from apive.pipeline.canonical_markdown import CanonicalMarkdownConverter

    monkeypatch.setattr(CanonicalMarkdownConverter, "convert_em", lambda self, el, text, parent_tags: "")
    assert to_canonical_markdown("<p>Pay <em>only</em> after approval.</p>") == "Pay only after approval."
    assert "plain text for <em>, <p>" in caplog.text
    monkeypatch.setattr(CanonicalMarkdownConverter, "escape", lambda self, text, parent_tags: "")
    kept = to_canonical_markdown("<p>Pay <em>only</em> after approval.</p>")
    assert kept == "```html\n<p>Pay <em>only</em> after approval.</p>\n```"


_WORDS = ["Approve", "rollout", "A7", "cutoff", "<", ">", "&amp;", "&lt;", "`", "|", "*", "_", "\\", "#", "-", "\n", " "]
_TAGS = ["p", "div", "span", "b", "em", "table", "tr", "td", "th", "ul", "ol", "li", "a", "pre", "code", "blockquote",
         "h2", "svg", "my-widget", "iframe", "button", "details", "summary", "dl", "dt", "dd", "caption", "br", "img"]


@pytest.mark.parametrize("seed", range(200))
def test_no_html_fails_or_loses_a_visible_word(seed):
    import random

    rng = random.Random(seed)
    parts = []
    for _ in range(rng.randint(1, 60)):
        tag = rng.choice(_TAGS)
        roll = rng.random()
        parts.append(rng.choice(_WORDS) if roll < 0.5 else f"<{tag}>" if roll < 0.8 else f"</{tag}>")
    html = "".join(parts)
    # Underscores are Markdown emphasis as often as text, so words are letters and digits.
    words = set(re.findall(r"[^\W_]+", html_lib.unescape(re.sub(r"<[^>]*>", " ", html)).casefold()))
    for converted in (to_canonical_markdown(html), canonicalize_markdown(html)):
        # A tag between two words may join them: every word is read in the output's letters.
        letters = "".join(re.findall(r"[^\W_]+", converted.replace("\\", "").casefold()))
        assert all(word in letters for word in words)


# -- Jira rendered HTML --------------------------------------------------------


@pytest.mark.parametrize("html, markdown", [
    ('<div class="panel" style="border-width: 1px;"><div class="panelHeader"><b>Rollout</b></div>'
     '<div class="panelContent"><p>Ship on Friday.</p></div></div>', "> **Panel:** Rollout\n>\n> Ship on Friday."),
    ('<div class="aui-message aui-message-warning warning shadowed information-macro"><p class="title">'
     '<span class="aui-icon icon-warning">Icon</span><strong>Careful</strong></p>'
     '<div class="message-content"><p>Do not run twice.</p></div></div>',
     "> **Warning:** Careful\n>\n> Do not run twice."),
    ('<div class="code panel"><div class="codeContent panelContent"><pre class="code-java">int x = 1;</pre>'
     '</div></div>', "```java\nint x = 1;\n```"),
    ('<p><a class="user-hover" rel="alex" href="/secure/ViewProfile.jspa?name=alex">Alex Kim</a> approves '
     '<img class="emoticon" alt="(y)" src="/thumbs_up.png"></p>', "@Alex Kim approves (y)"),
])
def test_jira_rendering_converts_under_the_contract(html, markdown):
    assert jira_markdown(html) == markdown


@pytest.mark.parametrize("markdown, canonical", [
    ('<p align="center"><img src="logo.png" alt="Logo"></p>\n\n```python\nimport os\n\n\ndef f(): ...\n```\n',
     '![Logo](logo.png)\n\n```python\nimport os\n\n\ndef f(): ...\n```\n'),
    ("- parent\n  - child <b>x</b>\n  - child2\n", "- parent\n  - child **x**\n  - child2\n"),
    ("- [ ] task <b>x</b>\n- [x] done\n", "- [ ] task **x**\n- [x] done\n"),
    ("> <div>\n> hi there\n> </div>\n", "> hi there\n"),
    ("Use List<String> here and Map<K>.\n", "Use List\\<String> here and Map\\<K>.\n"),
])
def test_markdown_keeps_its_structure_code_and_literal_text_when_html_is_converted(markdown, canonical):
    assert canonicalize_markdown(markdown) == canonical


@pytest.mark.parametrize("html", [
    "<p>Copy to C:\\Users\\&lt;name&gt;\\AppData</p>",
    "<p>a\\*b and <b>bold</b> &lt;tag&gt;</p>",
    "<ul><li>one <i>x</i></li><li>two<ul><li>three</li></ul></li></ul><p>after</p>",
])
def test_converted_markdown_is_already_canonical(html):
    markdown = to_canonical_markdown(html)
    assert canonicalize_markdown(markdown) == markdown
    assert not _html_in(markdown)


@pytest.mark.parametrize("html, markdown", [
    ('<p>text <!-- c --> more</p>', "text more"),
    ('<p><at id="0">Jane Doe</at> agrees <emoji alt="🙂"></emoji></p>', "@Jane Doe agrees 🙂"),
    ('<table><tr><th>Code</th></tr><tr><td><pre>a`b</pre></td></tr></table>', "| Code |\n| --- |\n| ``a`b`` |"),
])
def test_spacing_mentions_and_inline_code_follow_the_contract(html, markdown):
    assert to_canonical_markdown(html) == markdown


def test_a_macro_parameter_that_references_a_page_or_address_keeps_it():
    assert confluence_markdown(
        '<ac:structured-macro ac:name="include"><ac:parameter ac:name=""><ac:link>'
        '<ri:page ri:content-title="Other"/></ac:link></ac:parameter></ac:structured-macro>'
    ) == "*[include: Other]*"


def test_jira_monospace_and_a_mention_without_its_name():
    assert jira_markdown(
        '<p><a class="user-hover" rel="557058:abc" data-account-id="557058:abc"></a> runs <tt>make</tt></p>'
    ) == "@user:557058:abc runs `make`"

_PLAIN = MarkdownIt("commonmark").enable("table")


@pytest.mark.parametrize("html, markdown", [
    ("<p># of users is 5</p>", "\\# of users is 5"),
    ("<p>&gt; note</p>", "\\> note"),
    ("<p>- a</p><p>+ b</p>", "\\- a\n\n\\+ b"),
    ("<p>1. c</p><p>2) d</p>", "1\\. c\n\n2\\) d"),
    ("<p>Total<br>---</p>", "Total\\\n\\---"),
    ("<p>Total<br>===</p>", "Total\\\n\\==="),
    ("<p>___</p>", "\\___"),
    ("<p>```<br/>select 1</p><h2>After</h2>", "\\```\\\nselect 1\n\n## After"),
    ("<p>first\n# second</p>", "first\n\\# second"),
    ("<ul><li># one</li></ul>", "- \\# one"),
    ("<table><tr><th>a</th></tr><tr><td>- x</td></tr></table>", "| a |\n| --- |\n| \\- x |"),
])
def test_text_that_opens_a_line_with_a_block_marker_stays_text(html, markdown):
    converted = to_canonical_markdown(html)
    assert converted == markdown
    opened = {token.type for token in _PLAIN.parse(converted)}
    assert not opened & {"fence", "code_block", "blockquote_open", "ordered_list_open", "hr"}
    assert ("heading_open" in opened) == ("<h2>" in html)
    assert ("bullet_list_open" in opened) == ("<ul>" in html)


@pytest.mark.parametrize("html, markdown", [
    ("<p>a - b, 1. later, C# is #1, 3.14 and -5</p>", "a - b, 1. later, C# is #1, 3.14 and -5"),
    ("<p><b>x</b> # y</p>", "**x** # y"),
    ("<p>#hashtag</p>", "#hashtag"),
    ("<pre># code\n- x</pre>", "```\n# code\n- x\n```"),
    ("<p><code># c</code></p>", "`# c`"),
])
def test_a_marker_that_opens_no_block_is_left_as_written(html, markdown):
    assert to_canonical_markdown(html) == markdown


def test_text_between_square_brackets_keeps_its_own_brackets():
    assert to_canonical_markdown('<p><img alt="a]b [c" src="https://example.com/y.png"></p>') == (
        "![a\\]b \\[c](https://example.com/y.png)"
    )
    assert to_canonical_markdown('<p><a href="https://example.com">te]xt [1]</a></p>') == (
        "[te\\]xt \\[1\\]](https://example.com)"
    )
    assert to_canonical_markdown(
        '<p><a href="https://example.com"><img alt="i" src="https://example.com/i.png"></a></p>'
    ) == "[![i](https://example.com/i.png)](https://example.com)"


def test_each_choice_of_a_list_is_its_own_entry():
    assert to_canonical_markdown("<p><select><option>Alpha</option><option>Beta</option></select></p>") == "Alpha; Beta"


def test_empty_cells_are_written_alike_in_every_row():
    table = "<table><tr><th></th><th></th><th>x</th></tr><tr><td>1</td><td></td><td>2</td></tr></table>"
    assert to_canonical_markdown(table) == "| | | x |\n| --- | --- | --- |\n| 1 | | 2 |"


def test_a_confluence_macro_known_by_its_name_keeps_a_literal_body_as_code():
    macro = (
        '<ac:structured-macro ac:name="html"><ac:plain-text-body><![CDATA[<b>raw</b>\n<i>text</i>]]>'
        "</ac:plain-text-body></ac:structured-macro>"
    )
    assert confluence_markdown(macro) == "> *[html]*\n>\n> ```html\n> <b>raw</b>\n> <i>text</i>\n> ```"
    in_cell = confluence_markdown(f"<table><tr><th>a</th></tr><tr><td>{macro}</td></tr></table>")
    assert in_cell == "| a |\n| --- |\n| *[html]* `<b>raw</b> <i>text</i>` |"


def test_a_confluence_mention_reads_as_the_name_its_fetch_found():
    storage = (
        '<p>Ask <ac:link><ri:user ri:userkey="8ae1"/></ac:link>, '
        '<ac:link><ri:user ri:account-id="557:a"/></ac:link> or '
        '<ac:link><ri:user ri:userkey="8ae2"/></ac:link>; '
        '<ac:link><ri:user ri:userkey="8ae1"/><ac:link-body>the lead</ac:link-body></ac:link> knows.</p>'
        '<ac:structured-macro ac:name="profile"><ac:parameter ac:name="user"><ri:user ri:userkey="8ae1"/>'
        "</ac:parameter></ac:structured-macro>"
    )

    assert confluence_markdown(storage, {"8ae1": "Ada Example", "557:a": "Bo <x>"}) == (
        "Ask @Ada Example, @Bo \\<x> or @user:8ae2; @the lead knows.\n\n*[profile: user=@Ada Example]*"
    )
    assert "@user:8ae1" in confluence_markdown(storage)
    assert mentioned_people(storage) == (
        MentionedPerson("8ae1", "key"), MentionedPerson("557:a", "accountId"), MentionedPerson("8ae2", "key"),
    )


def test_a_mentioned_persons_name_stays_text_where_it_stands():
    names = {"a": "Ada [ACME]", "b": "Bo *x*"}
    user = {key: f'<ri:user ri:userkey="{key}"/>' for key in ("a", "b", "c")}
    link = {key: f"<ac:link>{element}</ac:link>" for key, element in user.items()}

    assert confluence_markdown(f"<p>{link['a']}(lead)</p>", names) == "@Ada \\[ACME\\](lead)"
    assert confluence_markdown(f"<p><code>{link['b']}</code></p>", names) == "`@Bo *x*`"
    macro = (
        '<ac:structured-macro ac:name="owners"><ac:parameter ac:name="users">'
        f"{user['a']}{user['c']}</ac:parameter></ac:structured-macro>"
    )
    assert confluence_markdown(macro, names) == "*[owners: users=@Ada \\[ACME\\], @user:c]*"


def test_a_confluence_macro_parameter_cannot_end_its_label():
    macro = (
        '<ac:structured-macro ac:name="foo"><ac:parameter ac:name="k">v]* [z</ac:parameter>'
        "<ac:rich-text-body><p>body</p></ac:rich-text-body></ac:structured-macro>"
    )
    assert confluence_markdown(macro) == "> *[foo: k=v\\]\\* \\[z]*\n>\n> body"
