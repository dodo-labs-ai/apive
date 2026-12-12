"""Confluence storage format as canonical Markdown.

Storage is the authored, version-pinned page body. Its vocabulary is open:
installed apps add macros freely, but every macro keeps one envelope of named
parameters and an optional rich-text or plain-text body. The converter reads
that envelope, so a macro it has no rule for still keeps all of its text:

- a panel macro (``info``, ``note``, ``warning``, ``tip``, ``panel``) is a
  labelled block quote;
- ``code`` and ``noformat`` are fenced blocks; ``expand`` is a block quote led
  by its title in bold; ``excerpt`` and ``details`` are their body;
- ``status`` is its title in brackets;
- any other macro is one line naming it and its parameters; one with a body is
  a block quote led by that line.

A macro's body is quoted under its label, so the Markdown profile reads each
block of the body under the macro it belongs to.

Storage that is not well formed is read as a browser reads it; the shared
converter's fallbacks keep every word of it.

A macro without a body states what the page embeds. What Confluence generates
for it when the page is viewed belongs to no page revision, so it is never
fetched. Template instructions shown only in the editor (``ac:placeholder``)
and opaque task identities are omitted; layout containers and inline comment
markers keep their content without their markup.
"""

from __future__ import annotations

from bs4 import Tag

from apive.pipeline.canonical_markdown import (
    CanonicalMarkdownConverter,
    fenced,
    labelled_quote,
    to_canonical_markdown,
)

__all__ = ["ConfluenceConverter", "confluence_markdown"]

_PANELS = {"info": "Info", "note": "Note", "warning": "Warning", "tip": "Tip", "panel": "Panel"}
_BODY_ONLY = {"excerpt", "details", "section", "column", "div", "span"}
_OMITTED = {"ac:placeholder", "ac:task-id", "ac:task-uuid", "ac:task-status", "ac:adf-attribute"}


def _gap(el: Tag) -> str:
    """The space an inline macro needs before it, when the text before it does not end in one."""
    previous = el.previous_sibling
    text = previous.get_text() if isinstance(previous, Tag) else str(previous or "")
    return " " if text and not text[-1].isspace() else ""


def _parameters(macro: Tag) -> list[tuple[str, str]]:
    """A macro's named parameters; a parameter that holds a reference reads as the name it references."""

    def value(parameter: Tag) -> str:
        text = " ".join(parameter.get_text().split())
        if text:
            return text
        resource = next((child for child in parameter.find_all(True) if child.name.startswith("ri:")), None)
        return _resource_name(resource) if isinstance(resource, Tag) else ""

    return [
        (str(parameter.get("ac:name") or ""), value(parameter))
        for parameter in macro.find_all("ac:parameter", recursive=False)
    ]


def _resource_name(resource: Tag) -> str:
    """The readable name a resource reference (``ri:*``) carries."""

    for attribute in ("ri:content-title", "ri:filename", "ri:value", "ri:space-key", "ri:username"):
        if resource.get(attribute):
            return str(resource[attribute])
    return ""


class ConfluenceConverter(CanonicalMarkdownConverter):
    """Storage-format elements under the canonical Markdown contract."""

    inline_elements = CanonicalMarkdownConverter.inline_elements | {
        "ac:link", "ac:emoticon", "ac:parameter", "ri:user", "ri:page", "ri:attachment", "ri:url",
    }

    def omits(self, el: Tag) -> bool:
        # Editor instructions, task identities and macro settings are not page text;
        # a macro states the parameters it reads, and an ADF extension reads as its fallback.
        if el.name in _OMITTED:
            return True
        parent = el.parent
        if el.name == "ac:parameter":
            return parent is not None and parent.name in {"ac:structured-macro", "ac:macro"}
        return (
            parent is not None and parent.name == "ac:adf-extension"
            and el.name != "ac:adf-fallback" and parent.find("ac:adf-fallback") is not None
        )

    def convert_ac_structured_macro(self, el, text, parent_tags):
        name = str(el.get("ac:name") or "").strip()
        parameters = _parameters(el)
        values = dict(parameters)
        plain = el.find("ac:plain-text-body", recursive=False)
        rich = el.find("ac:rich-text-body", recursive=False)
        body = self.process_tag(rich, parent_tags=parent_tags) if isinstance(rich, Tag) else ""
        inline = "_inline" in parent_tags or el.find_parent("p") is not None
        if name in {"code", "noformat"} and isinstance(plain, Tag):
            code = plain.get_text()
            if inline:
                return "`" + " ".join(code.split()) + "`"
            return fenced(code, values.get("language", ""))
        if name in _PANELS and not inline:
            return labelled_quote(_PANELS[name], values.get("title", ""), body)
        if name == "expand" and not inline:
            return labelled_quote(values.get("title") or "Expand", "", body)
        if name in _BODY_ONLY and rich is not None:
            return body if inline else f"\n\n{body.strip()}\n\n"
        if name == "status":
            return f"{_gap(el)}[{values.get('title') or 'status'}] "
        described = ", ".join(f"{key}={value}" if key else value for key, value in parameters if value)
        line = f"*[{name}: {described}]*" if described else f"*[{name}]*"
        if isinstance(plain, Tag) and plain.get_text().strip():
            body = plain.get_text()
        if inline:
            return _gap(el) + f"{line} {' '.join(body.split())}".rstrip() + " "
        if body.strip():
            # A block quote led by the macro's envelope, so its body reads under its name.
            return "\n\n" + "\n".join(f"> {row}".rstrip() for row in (line, "", *body.strip("\n").split("\n"))) + "\n\n"
        return f"\n\n{line}\n\n"

    convert_ac_macro = convert_ac_structured_macro

    def convert_ac_parameter(self, el, text, parent_tags):
        # A parameter outside a macro envelope is still authored text.
        return "" if el.parent is not None and el.parent.name in {"ac:structured-macro", "ac:macro"} else text

    def convert_ac_plain_text_body(self, el, text, parent_tags):
        return ""

    def convert_ac_rich_text_body(self, el, text, parent_tags):
        return text

    def convert_ac_placeholder(self, el, text, parent_tags):
        return ""

    def convert_ac_task_id(self, el, text, parent_tags):
        return ""

    convert_ac_task_uuid = convert_ac_task_id
    convert_ac_task_status = convert_ac_task_id

    def convert_ac_task_list(self, el, text, parent_tags):
        return "\n\n" + text.strip("\n") + "\n\n"

    def convert_ac_task(self, el, text, parent_tags):
        status = el.find("ac:task-status", recursive=False)
        done = isinstance(status, Tag) and status.get_text().strip().lower() == "complete"
        body = el.find("ac:task-body", recursive=False)
        content = self.inline(body) if isinstance(body, Tag) else ""
        nested = "".join(
            self.process_tag(child, parent_tags=parent_tags)
            for child in el.find_all("ac:task-list", recursive=False)
        ).strip("\n")
        sub = "".join(f"\n  {line}" if line else "\n" for line in nested.split("\n")) if nested else ""
        return f"- [{'x' if done else ' '}] {content}{sub}\n"

    def convert_ac_task_body(self, el, text, parent_tags):
        return text

    def convert_ac_link(self, el, text, parent_tags):
        body = el.find(["ac:link-body", "ac:plain-text-link-body"], recursive=False)
        label = " ".join((body.get_text() if isinstance(body, Tag) else "").split())
        anchor = str(el.get("ac:anchor") or "")
        user = el.find("ri:user")
        if isinstance(user, Tag):
            if label:
                return f"@{label.removeprefix('@')}"
            identity = user.get("ri:account-id") or user.get("ri:userkey") or user.get("ri:username") or ""
            return f"@user:{identity}"
        attachment = el.find("ri:attachment")
        if isinstance(attachment, Tag):
            name = _resource_name(attachment)
            return f"[attachment: {name}]" + (f" {label}" if label and label != name else "")
        url = el.find("ri:url")
        if isinstance(url, Tag) and url.get("ri:value"):
            return f"[{label or url['ri:value']}]({url['ri:value']})"
        resource = next((child for child in el.find_all(True) if child.name.startswith("ri:")), None)
        target = _resource_name(resource) if isinstance(resource, Tag) else ""
        if anchor:
            target = f"{target}#{anchor}" if target else f"#{anchor}"
        if label and target and label != target:
            return f"{label} (page: {target})"
        return label or (f"page: {target}" if target else "")

    def convert_ac_link_body(self, el, text, parent_tags):
        return ""

    convert_ac_plain_text_link_body = convert_ac_link_body

    def convert_ac_image(self, el, text, parent_tags):
        alt = " ".join(str(el.get("ac:alt") or el.get("ac:title") or "").split())
        caption = el.find("ac:caption", recursive=False)
        caption_text = self.inline(caption) if isinstance(caption, Tag) else ""
        url = el.find("ri:url")
        attachment = el.find("ri:attachment")
        if isinstance(url, Tag) and url.get("ri:value"):
            image = f"![{alt}]({url['ri:value']})"
        elif isinstance(attachment, Tag) and _resource_name(attachment):
            name = _resource_name(attachment)
            image = f"![{alt or name}]({name})"
        else:
            image = alt
        return f"{image} {caption_text}".strip() if caption_text else image

    def convert_ac_caption(self, el, text, parent_tags):
        return ""

    def convert_ac_emoticon(self, el, text, parent_tags):
        fallback = str(el.get("ac:emoji-fallback") or "").strip()
        name = str(el.get("ac:name") or el.get("ac:emoji-shortname") or "").strip().strip(":")
        return fallback or (f":{name}:" if name else "")

    def convert_ac_adf_extension(self, el, text, parent_tags):
        fallback = el.find("ac:adf-fallback")
        if isinstance(fallback, Tag):
            return self.process_tag(fallback, parent_tags=parent_tags)
        return text

    def convert_ac_adf_node(self, el, text, parent_tags):
        return text

    def convert_ac_adf_attribute(self, el, text, parent_tags):
        return ""

    def convert_ri_user(self, el, text, parent_tags):
        identity = el.get("ri:account-id") or el.get("ri:userkey") or el.get("ri:username") or ""
        return f"@user:{identity}" if identity else ""

    def convert_ri_page(self, el, text, parent_tags):
        return _resource_name(el)

    convert_ri_attachment = convert_ri_page
    convert_ri_space = convert_ri_page
    convert_ri_url = convert_ri_page


def confluence_markdown(storage: str) -> str:
    """A Confluence page body in storage format, as canonical Markdown."""

    return to_canonical_markdown(storage, ConfluenceConverter)
