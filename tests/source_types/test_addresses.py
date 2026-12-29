"""Two spellings of one document's address share a key, and two documents never do."""

from __future__ import annotations

import pytest

from apive.source_types import address_key, address_keys
from apive.source_types.addresses import provider_address, web_address

NOTION_ID = "0123456789abcdef0123456789abcdef"
NOTION_DASHED = "01234567-89ab-cdef-0123-456789abcdef"

SAME = {
    "confluence": [
        "https://acme.atlassian.net/wiki/spaces/PAY/pages/123/Payroll+guide",
        "https://ACME.atlassian.net/wiki/spaces/PAY/pages/123",
        "http://acme.atlassian.net/wiki/spaces/OTHER/pages/123/Renamed?focusedCommentId=9#comment-9",
        "https://acme.atlassian.net/wiki/pages/viewpage.action?pageId=123",
        # As Confluence reports it, without the path it is served under.
        "https://acme.atlassian.net/spaces/PAY/pages/123/Payroll+guide",
    ],
    "jira": [
        "https://jira.example.com/browse/PAYR-123",
        "https://jira.example.com/browse/payr-123?focusedCommentId=77&page=x#comment-77",
        "https://jira.example.com:443/browse/PAYR-123/",
        "https://jira.example.com/projects/PAYR/issues/PAYR-123?filter=allopenissues",
        "https://jira.example.com/jira/software/projects/PAYR/boards/1?selectedIssue=PAYR-123",
        "https://jira.example.com/secure/RapidBoard.jspa?rapidView=1&selectedIssue=PAYR-123",
    ],
    "github_repo": [
        "https://github.example.com/acme/Handbook/blob/main/docs/Guide.md",
        "https://github.example.com/Acme/handbook/blob/main/docs/Guide.md?plain=1#L10-L20",
        "https://github.example.com/acme/handbook/blob/main/docs/%47uide.md",
        "https://github.example.com/acme/handbook/blame/main/docs/Guide.md",
        "https://github.example.com/acme/handbook/raw/main/docs/Guide.md",
    ],
    "linear": [
        "https://linear.app/acme/issue/ENG-21",
        "https://LINEAR.app/Acme/issue/eng-21/renamed?source=mail#comment",
    ],
    "feishu": [
        "https://www.feishu.cn/wiki/AbC1",
        " https://team.feishu.cn/wiki/AbC1 ",
        "https://team.larkoffice.com/wiki/AbC1?from=share",
        "https://team.larksuite.com/wiki/AbC1/#heading",
    ],
    "notion": [
        f"https://www.notion.so/acme/Payroll-guide-{NOTION_ID}",
        f"https://notion.so/{NOTION_ID}?pvs=4",
        f"https://acme.notion.site/{NOTION_DASHED}",
        f"https://acme.notion.site/Payroll-guide-{NOTION_DASHED}",
        f"https://www.notion.so/acme/{'f' * 32}?v={'e' * 32}&p={NOTION_ID}",
    ],
    "documentation_website": [
        "https://docs.example.com/guide/",
        "https://docs.example.com/guide/index.html",
        "https://docs.example.com//guide?utm_source=mail#install",
    ],
}

DIFFERENT = {
    "confluence": [
        "https://acme.atlassian.net/wiki/spaces/PAY/pages/123",
        "https://acme.atlassian.net/wiki/spaces/PAY/pages/124",
        "https://other.atlassian.net/wiki/spaces/PAY/pages/123",
        "https://acme.atlassian.net/wiki/display/PAY/Guide",
        "https://acme.atlassian.net/wiki/display/PAY/A+B",
        "https://acme.atlassian.net/wiki/display/PAY/A%2BB",
    ],
    "linear": [
        "https://linear.app/acme/issue/ENG-21",
        "https://linear.app/other/issue/ENG-21",
        "https://linear.app/acme/issue/ENG-22",
    ],
    "feishu": ["https://team.feishu.cn/wiki/AbC1", "https://team.feishu.cn/wiki/abc1"],
    "jira": ["https://jira.example.com/browse/PAYR-123", "https://jira.example.com/browse/PAYR-1234"],
    "github_repo": [
        "https://github.example.com/acme/handbook/blob/main/docs/Guide.md",
        "https://github.example.com/acme/handbook/blob/main/docs/guide.md",
        "https://github.example.com/acme/handbook/blob/next/docs/Guide.md",
    ],
    "documentation_website": ["https://docs.example.com/guide", "https://docs.example.com/guide/install"],
}


@pytest.mark.parametrize("source_type", SAME)
def test_spellings_of_one_address_share_a_key(source_type) -> None:
    keys = {address_key(source_type, url) for url in SAME[source_type]}

    assert len(keys) == 1 and None not in keys, keys
    # A lookup does not know the type that stored the page, so it asks by every type's rule.
    assert all(keys <= set(address_keys(url)) for url in SAME[source_type])


@pytest.mark.parametrize("source_type", DIFFERENT)
def test_two_documents_keep_two_keys(source_type) -> None:
    urls = DIFFERENT[source_type]

    assert len({address_key(source_type, url) for url in urls}) == len(urls)


def test_a_confluence_space_overview_is_found_with_and_without_the_served_path() -> None:
    reported, shown = "https://acme.atlassian.net/spaces/PAY/overview", "https://acme.atlassian.net/wiki/spaces/PAY/overview"

    assert address_key("confluence", reported) == address_key("confluence", shown)


def test_any_other_web_page_is_its_query_in_any_order_without_its_fragment() -> None:
    page = web_address("https://example.com/page?b=2&a=1")

    assert web_address("http://example.com/page/?a=1&b=2#top") == page
    assert page not in {web_address("https://example.com/page?a=1"), web_address("https://example.com:8443/page?a=1&b=2")}


@pytest.mark.parametrize("url", ["", "notes/a.md", "file:///tmp/a.md", "https://", "https://[bad", "javascript:x"])
def test_what_is_no_web_address_has_no_key(url) -> None:
    assert address_key("documentation_website", url) is None
    assert list(address_keys(url)) == []
    assert provider_address(url) is None


def test_an_address_too_long_to_index_has_no_key() -> None:
    assert address_key("documentation_website", "https://docs.example.com/" + "a" * 2000) is None
