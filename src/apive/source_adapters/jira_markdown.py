"""Jira's rendered field HTML as canonical Markdown.

Jira renders a description or comment from its wiki markup into HTML. Most of
it is standard HTML; Jira's own elements are its panels, its message macros
(``{info}``, ``{warning}`` and the like), its code panels and its user
mentions. A panel or message is a labelled block quote, a code panel is a
fenced block with the language Jira names in the ``code-<language>`` class,
and a mention is ``@Display Name``.
"""

from __future__ import annotations

from bs4 import Tag

from apive.pipeline.canonical_markdown import (
    CanonicalMarkdownConverter,
    labelled_quote,
    to_canonical_markdown,
)

__all__ = ["JiraConverter", "jira_markdown"]

_MESSAGES = {"info": "Info", "note": "Note", "warning": "Warning", "tip": "Tip",
             "success": "Success", "error": "Error"}


def _classes(el: Tag) -> set[str]:
    return set(el.get("class") or ())


class JiraConverter(CanonicalMarkdownConverter):
    """Jira's rendered elements under the canonical Markdown contract."""

    def convert_div(self, el, text, parent_tags):
        classes = _classes(el)
        if "_inline" in parent_tags:
            return text
        if "panel" in classes and not classes & {"code", "preformatted"}:
            header = el.find(class_="panelHeader")
            content = el.find(class_="panelContent")
            title = self.inline(header) if isinstance(header, Tag) else ""
            body = self.process_tag(content, parent_tags=parent_tags) if isinstance(content, Tag) else text
            return labelled_quote("Panel", title, body)
        kind = next((label for name, label in _MESSAGES.items()
                     if {name, f"aui-message-{name}"} & classes), None)
        if kind and ({"aui-message", "information-macro"} & classes):
            title_node = el.find(class_="title")
            title = self.inline(title_node) if isinstance(title_node, Tag) else ""
            body = "".join(self.process_element(child, parent_tags)
                           for child in el.children if child is not title_node)
            return labelled_quote(kind, title, body)
        return super().convert_div(el, text, parent_tags)

    def omits(self, el: Tag) -> bool:
        return el.name == "span" and bool(_classes(el) & {"aui-icon", "icon"})

    def convert_span(self, el, text, parent_tags):
        # Icon glyphs carry a placeholder word, not authored text.
        return "" if _classes(el) & {"aui-icon", "icon"} else text

    def convert_a(self, el, text, parent_tags):
        if _classes(el) & {"user-hover", "user-mention"}:
            name = " ".join(el.get_text().split()).removeprefix("@")
            if name:
                return f"@{name}"
            rel = el.get("rel")
            identity = (el.get("data-account-id") or el.get("data-username")
                        or (" ".join(rel) if isinstance(rel, list) else rel) or "")
            return f"@user:{identity}" if identity else ""
        return super().convert_a(el, text, parent_tags)

    def convert_img(self, el, text, parent_tags):
        if "emoticon" in _classes(el):
            return " ".join((el.get("alt") or "").split())
        return super().convert_img(el, text, parent_tags)


def jira_markdown(rendered_html: str) -> str:
    """A Jira field's rendered HTML, as canonical Markdown."""

    return to_canonical_markdown(rendered_html, JiraConverter)
