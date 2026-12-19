"""A documentation website page read into Markdown: each generator's policy, and Markdown written for the page."""

from __future__ import annotations

from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from apive.genes.documentation_page import (
    rendered_page_title,
    author_markdown,
    author_markdown_url,
    llms_txt_markdown_url,
    llms_txt_pages,
    markdown_image_urls,
    policy_for,
    read_rendered_page,
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "documentation_website"
PAGE_URL = "https://docs.example.test/handbook/guides/page/"
GENERATORS = ("mkdocs_material", "docusaurus", "sphinx", "hugo_docsy", "jekyll_just_the_docs", "generic")


@pytest.mark.parametrize("generator", GENERATORS)
def test_each_generators_page_reads_to_its_expected_markdown(generator):
    html = (FIXTURES / f"{generator}.html").read_bytes()
    page = read_rendered_page(html, PAGE_URL)

    assert rendered_page_title(html) == page.title
    assert page.policy == generator
    assert f"# {page.title}\n\n{page.markdown}" == (FIXTURES / f"{generator}.md").read_text()


@pytest.mark.parametrize(
    ("head", "body", "policy"),
    [
        (
            '<meta name="generator" content="mkdocs-1.6.1, mkdocs-material-9.6.0">',
            "<div class='md-content'><article class='md-content__inner'>x</article></div>",
            "mkdocs_material",
        ),
        (
            '<meta name="generator" content="Docusaurus v3.6.0">',
            "<article><div class='theme-doc-markdown'>x</div></article>",
            "docusaurus",
        ),
        (
            '<meta name="generator" content="Jekyll v4.3.4">',
            "<div id='main-content'><main>x</main></div>",
            "jekyll_just_the_docs",
        ),
        # The Sphinx and Docsy themes often name no generator; their markup does.
        ("", "<div class='body' role='main'>x</div>", "sphinx"),
        ("", "<div class='td-content'>x</div>", "hugo_docsy"),
        # A named generator whose theme markup is missing, or an unknown one, reads as generic.
        ('<meta name="generator" content="Jekyll v4.3.4">', "<main>x</main>", "generic"),
        ('<meta name="generator" content="Pelican">', "<main>x</main>", "generic"),
        # Only the Sphinx and Docsy markup stands in for a generator, and only when the page names none.
        ('<meta name="generator" content="Astro v4">', "<main id='main-content'>x</main>", "generic"),
        ("", "<div id='main-content'><main>x</main></div>", "generic"),
        ('<meta name="generator" content="Astro v4">', "<div class='td-content'>x</div>", "generic"),
    ],
    ids=[
        "meta-mkdocs",
        "meta-docusaurus",
        "meta-jekyll",
        "marker-sphinx",
        "marker-docsy",
        "jekyll-other-theme",
        "unknown",
        "other-generator-with-jekyll-markup",
        "no-generator-with-jekyll-markup",
        "other-generator-with-docsy-markup",
    ],
)
def test_the_policy_is_the_named_generators_else_the_theme_its_markup_shows(head, body, policy):
    soup = BeautifulSoup(f"<html><head>{head}</head><body>{body}</body></html>", "html.parser")

    assert policy_for(soup).name == policy


def test_a_pages_images_resolve_against_it_and_decorative_ones_are_dropped():
    html = (
        "<main><h1>Deploy</h1>"
        '<p><img src="../img/flow.png" alt="Flow"></p>'
        '<p><img src="../img/flow.png" alt="Flow again"></p>'
        '<p><img src="data:image/png;base64,iVBORw0KGgo=" alt=""></p>'
        '<p><img src="spacer.png" role="presentation" alt=""></p>'
        '<p><img src="https://cdn.example.test/badge.png" alt="Badge"></p>'
        "</main>"
    )

    page = read_rendered_page(html, PAGE_URL)

    assert page.images == (
        "https://docs.example.test/handbook/guides/img/flow.png",
        "https://cdn.example.test/badge.png",
    )
    assert "![Flow](https://docs.example.test/handbook/guides/img/flow.png)" in page.markdown
    assert "data:image" not in page.markdown and "spacer.png" not in page.markdown


def test_the_title_is_the_first_heading_else_the_open_graph_title_else_the_document_title():
    with_heading = read_rendered_page("<main><h1>Deploy</h1><p>Body</p></main>", PAGE_URL)
    with_og = read_rendered_page(
        '<html><head><meta property="og:title" content="Rollback"><title>Site</title></head><body><main><p>Body</p></main></body></html>',
        PAGE_URL,
    )
    with_title = read_rendered_page(
        "<html><head><title>Upgrade</title></head><body><main><p>Body</p></main></body></html>", PAGE_URL
    )

    assert (with_heading.title, with_heading.markdown) == ("Deploy", "Body\n")
    assert with_og.title == "Rollback"
    assert with_title.title == "Upgrade"


def test_the_title_alone_is_read_as_the_page_reads_it():
    html = '<html><head><title>Deploy | Handbook</title></head><body><main><h1><a href="#deploy">Deploy</a></h1></main></body></html>'

    assert rendered_page_title(html) == read_rendered_page(html, PAGE_URL).title == "Deploy"
    assert rendered_page_title("<html><head><title>Upgrade</title></head><body><p>Body</p></body></html>") == "Upgrade"
    assert rendered_page_title("<p>Body</p>") == ""


def test_discovery_and_rendering_drop_the_same_title_decorations():
    html = (
        '<meta name="generator" content="mkdocs-1.6.1"><main class="md-content">'
        '<h1 id="deploy">Deploy<span aria-hidden="true">icon</span><a class="headerlink" href="#deploy">¶</a></h1>'
        '<p>Body</p></main>'
    )

    assert rendered_page_title(html) == read_rendered_page(html, PAGE_URL).title == "Deploy"


def test_a_rendered_heading_keeps_a_link_to_another_section():
    page = read_rendered_page(
        '<main><h1>Deploy</h1><h2 id="next">See <a href="#requirements">requirements</a></h2></main>',
        PAGE_URL,
    )

    assert page.markdown == "## See [requirements](#requirements)\n"


def test_authored_headings_keep_cross_references_and_inline_code():
    markdown = (
        "## See [requirements](#requirements)\n\n## [Next](#requirements)\n\n"
        "## `[Example](#example)`\n\n## [Requirements](#requirements)\n\n## [Requirements](#requirements)\n"
    )

    assert author_markdown(markdown).markdown == markdown.replace("## [Requirements](#requirements)", "## Requirements", 1)


def test_heading_cleanup_preserves_the_authors_code_line_endings():
    example = "~~~md\r\n# [Literal](#literal)\r\n~~~\r\n\r\n"
    assert author_markdown(example + "## [After](#after)\r\n").markdown == example + "## After\n"


@pytest.mark.parametrize("outer, inner", [("~~~~", "```"), ("````", "```"), ("```", "~~~")])
def test_a_heading_inside_an_example_is_literal_until_its_matching_fence(outer, inner):
    example = f"{outer}markdown\n{inner}\n# [Sample](#sample)\n{inner}\n{outer}\n\n"

    assert author_markdown(example + "## [After](#after)\n").markdown == example + "## After\n"


def test_a_heading_that_links_to_its_own_anchor_reads_as_its_text():
    page = read_rendered_page(
        '<main><h1>Deploy</h1><h2 id="roll"><a class="toclink" href="#roll">Roll back</a></h2><p>Undo it.</p>'
        '<h2 id="see">See <a href="https://docs.example.test/ops/">operations</a></h2></main>',
        PAGE_URL,
    )

    assert page.markdown == "## Roll back\n\nUndo it.\n\n## See [operations](https://docs.example.test/ops/)\n"


def test_author_markdown_headings_that_link_to_their_own_anchor_read_as_their_text():
    page = author_markdown(
        "# [Creating projects](#creating-projects)\n\n## [Target directory](#target-directory)\n\n"
        "See [layout](#layout).\n\n```toml\n# [tool](#not-a-heading)\n```\n"
    )

    assert page.title == "Creating projects"
    assert page.markdown == (
        "## Target directory\n\nSee [layout](#layout).\n\n```toml\n# [tool](#not-a-heading)\n```\n"
    )


def test_a_declared_markdown_alternate_is_found_relative_to_the_page():
    html = '<html><head><link rel="alternate" type="text/markdown" href="index.md"></head></html>'

    assert author_markdown_url(html, PAGE_URL) == f"{PAGE_URL}index.md"
    assert author_markdown_url("<html><head></head></html>", PAGE_URL) is None


def test_an_llms_txt_entry_is_the_markdown_of_the_page_it_names():
    listed = llms_txt_pages(
        "# Handbook\n\n- [Page](https://docs.example.test/handbook/guides/page.md)\n- [Other](/handbook/other/index.md)\n",
        "https://docs.example.test/handbook/llms.txt",
    )

    assert llms_txt_markdown_url(listed, PAGE_URL) == "https://docs.example.test/handbook/guides/page.md"
    assert llms_txt_markdown_url(listed, "https://docs.example.test/handbook/other/") == (
        "https://docs.example.test/handbook/other/index.md"
    )
    assert llms_txt_markdown_url(listed, "https://docs.example.test/handbook/missing/") is None


def test_author_markdown_drops_its_front_matter_and_leading_heading():
    markdown = author_markdown(
        "---\ntitle: Deploy the service\n---\n\n# Deploy the service\n\nDeploys run on Tuesday.\n"
    )
    untitled = author_markdown("# Rollback\n\nUndo a deploy.\n")

    assert (markdown.title, markdown.markdown) == ("Deploy the service", "Deploys run on Tuesday.\n")
    assert (untitled.title, untitled.markdown) == ("Rollback", "Undo a deploy.\n")


def test_author_markdowns_images_resolve_against_the_markdown_file():
    urls = markdown_image_urls(
        "![Flow](flow.png) ![Badge](https://cdn.example.test/badge.png) ![Inline](data:image/png;base64,AA==)",
        "https://docs.example.test/handbook/guides/page/index.md",
    )

    assert urls[:2] == ("https://docs.example.test/handbook/guides/page/flow.png", "https://cdn.example.test/badge.png")
    assert not any(url.startswith("data:") for url in urls)
