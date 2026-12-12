"""Jira's rendered field HTML as canonical Markdown.

Jira renders a description or comment from its wiki markup into HTML. Most of
it is standard HTML; Jira's own elements are its panels, its message macros
(``{info}``, ``{warning}`` and the like), its code panels and its user
mentions. A panel or message is a labelled container
(:mod:`apive.pipeline.labelled_containers`), a code panel is a fenced block
with the language Jira names in the ``code-<language>`` class, and a mention
is ``@Display Name``.
"""

from __future__ import annotations

from bs4 import Tag

from apive.pipeline.canonical_markdown import CanonicalMarkdownConverter, to_canonical_markdown
from apive.pipeline.labelled_containers import LabelledContainer, bold_label

__all__ = ["JiraConverter", "jira_markdown"]

_MESSAGES = {"info": "Info", "note": "Note", "warning": "Warning", "tip": "Tip",
             "success": "Success", "error": "Error"}


def _classes(el: Tag) -> set[str]:
    return set(el.get("class") or ())


class JiraConverter(CanonicalMarkdownConverter):
    """Jira's rendered elements under the canonical Markdown contract."""

    def labelled_container(self, el, parent_tags):
        classes = _classes(el) if el.name == "div" else set()
        if "panel" in classes and not classes & {"code", "preformatted"}:
            header = el.find(class_="panelHeader", recursive=False)
            content = el.find(class_="panelContent", recursive=False)
            title = self.inline(header) if isinstance(header, Tag) else ""
            body = (
                self.process_tag(content, parent_tags={*parent_tags, el.name}) if isinstance(content, Tag)
                else self.content(el, parent_tags, without=header)
            )
            return LabelledContainer(bold_label("Panel", title), body)
        kind = next((label for name, label in _MESSAGES.items()
                     if {name, f"aui-message-{name}"} & classes), None)
        if kind and ({"aui-message", "information-macro"} & classes):
            title_node = el.find(class_="title", recursive=False)
            title = self.inline(title_node) if isinstance(title_node, Tag) else ""
            return LabelledContainer(bold_label(kind, title), self.content(el, parent_tags, without=title_node))
        return super().labelled_container(el, parent_tags)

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
