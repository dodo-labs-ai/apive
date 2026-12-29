"""Docx layout, visible text and stable attachment references."""

import pytest

from apive.genes.feishu_markdown import feishu_markdown


def block(key, kind, *children, **payload):
    return {"block_id": key, "block_type": kind, "children": list(children), **payload}


def run(content, **style):
    return {"text_run": {"content": content, "text_element_style": style}}


def text(key, content):
    return block(key, 2, text={"elements": [run(content)]})


def render(*blocks, roots=None):
    page = block("Doc", 1, *(roots or [b["block_id"] for b in blocks]), page={"elements": [run("Title")]})
    return feishu_markdown({"blocks": [*blocks, page], "mention_names": {"ou_1": "Ada"}})


def test_rich_text_and_references_preserve_case_and_display_names():
    output = render(
        block(
            "b",
            2,
            text={
                "elements": [
                    run("Strong", bold=True),
                    run(" and "),
                    run("light", italic=True),
                    run(" old", strikethrough=True),
                    run(" code", inline_code=True),
                    run("site", link={"url": "https://example.org/a%20b"}),
                    {"mention_user": {"user_id": "ou_1"}},
                    {"mention_user": {"user_id": "ou_2"}},
                    {"mention_doc": {"url": "https%3A%2F%2Fexample.org%2FWiki", "title": "Notes"}},
                    {"equation": {"content": "x+y"}},
                    {"reminder": {"expire_time": "1735689600000"}},
                    {"inline_file": {"file_token": "AbC", "name": "doc.pdf"}},
                ]
            },
        )
    )
    assert "**Strong** and *light* ~~old~~" in output
    assert "` code`" in output and "[site](https://example.org/a%20b)" in output
    assert "@Ada@user:ou_2[Notes](https://example.org/Wiki)$x+y$" in output
    assert "2025-01-01" in output and "[doc.pdf](feishu:media/AbC)" in output


def test_escapes_only_authored_structure_and_preserves_code():
    value = "# heading\n> note\n- bullet\n* star\n1. first\n```\n<div>\n%AB"
    output = render(
        text("a", value),
        block("b", 2, text={"elements": [run("1"), run(". split")]}),
        block("c", 14, code={"elements": [run(value)]}),
    )
    assert output.startswith("\\# heading\n\\> note\n\\- bullet\n\\* star\n1\\. first\n\\```\n\\<div>\n%AB")
    assert "1\\. split" in output
    assert f"````\n{value}\n````" in output


@pytest.mark.parametrize("level", range(1, 10))
def test_heading(level):
    assert render(block("h", level + 2, **{f"heading{level}": {"elements": [run("Title")]}})) == (
        "#" * min(level, 6) + " Title"
    )


def test_quote_callout_order_and_nested_lists():
    blocks = [
        block("a", 19, "b", "c", callout={}),
        block("b", 12, "d", bullet={"elements": [run("Task")]}),
        block("c", 17, todo={"style": {"done": True}, "elements": [run("Done")]}),
        block("d", 13, ordered={"elements": [run("Step")]}),
        block("q", 34, "p"),
        text("p", "Quote"),
        block("s", 15, quote={"elements": [run("Short")]}),
    ]
    output = render(*blocks, roots=["a", "q", "s"])
    assert output.startswith("> **Callout**\n>\n> - Task")
    assert ">   1. Step" in output and "> - [x] Done" in output
    assert output.endswith("> Quote\n\n> Short")


def test_table_spans_and_flattened_paragraphs():
    cells = list("ABCDEF")
    props = {
        "row_size": 3,
        "column_size": 2,
        "merge_info": [
            {"col_span": 2},
            {},
            {"row_span": 2},
            {},
            {},
            {},
        ],
    }
    blocks = [block("t", 31, table={"cells": cells, "property": props})]
    for key, value in zip(cells, ("Heading", "", "Team", "a|b", "", "c\nd"), strict=True):
        blocks.extend([block(key, 32, key + "text"), text(key + "text", value)])
    assert render(*blocks, roots=["t"]) == ("| Heading | Heading |\n| --- | --- |\n| Team | a\\|b |\n| Team | c d |")


def test_media_caption_file_and_inline_file_match_the_same_attachment():
    output = render(
        block("a", 27, image={"token": "Img", "caption": {"content": "Map <start>"}}),
        block("b", 23, file={"token": "Pdf", "name": "Plan.pdf"}),
        block("c", 2, text={"elements": [{"file": {"file_token": "Pdf", "source_block_id": "b"}}]}),
    )
    assert "![Map \\<start>](feishu:media/Img)" in output
    assert output.count("[Plan.pdf](feishu:media/Pdf)") == 2


def test_navigation_omitted_and_unknown_content_precedes_whiteboard_placeholder():
    output = render(
        block("a", 24, "b"),
        block("b", 25, "c"),
        block("c", 48, "d"),
        block("d", 49, "board"),
        block("board", 43, "inner", board={"token": "private"}),
        block(
            "inner",
            101,
            "a",
            task={
                "title": "Launch",
                "url": "https://example.org/path",
                "elements": [run("Child")],
                "inline_file": {"file_token": "P", "name": "plan.pdf"},
            },
        ),
        block("x", 42, wiki_catalog={"title": "Hide"}),
        block("y", 50, sub_page_list={"title": "Hide"}),
        block("z", 22),
        roots=["a", "x", "y", "z"],
    )
    assert output.index("Launch") < output.index("Child") < output.index("Whiteboard")
    assert "https://example.org/path" in output and "feishu:media/P" in output and output.endswith("---")
    assert all(value not in output for value in ("Hide", "private", "Title"))


def test_only_the_failing_block_falls_back_and_logs_its_identity(caplog):
    output = render(
        block("a", 3, heading1={"elements": [run("Keep")]}),
        block(
            "b",
            2,
            text={
                "elements": [
                    run("word"),
                    {"inline_file": {"file_token": "P", "name": "plan.pdf"}},
                    {"reminder": {"expire_time": "1735689600000"}},
                ],
                "description": "Other visible words",
            },
        ),
    )
    assert output.startswith("# Keep") and "Other visible words" in output and "word" in output
    assert "feishu:media/P" in output and "2025-01-01" in output
    assert "Doc block b" in caplog.text


def test_linked_html_and_split_fences_stay_authored_text():
    body = render(
        block(
            "a",
            2,
            text={
                "elements": [
                    run("<b>linked</b>", link={"url": "https://example.org/"}),
                    run("\n`"),
                    run("``python"),
                ]
            },
        )
    )
    assert body == "[\\<b>linked\\</b>](https://example.org/)\n\\```python"
