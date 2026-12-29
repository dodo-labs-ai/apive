"""Read the Docx page tree in provider order, using only the stored snapshot."""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timezone
from textwrap import indent
from urllib.parse import unquote

from apive.genes.feishu_api import valid_token
from apive.pipeline.labelled_containers import LabelledContainer, bold_label

logger = logging.getLogger(__name__)
_TEXT = {
    2: "text",
    **{n + 2: f"heading{n}" for n in range(1, 10)},
    12: "bullet",
    13: "ordered",
    14: "code",
    15: "quote",
    17: "todo",
}
_NAVIGATION = {42, 50}
_VISIBLE = {"content", "text", "title", "name", "caption", "summary", "description", "label", "url", "link"}
_LEADING = re.compile(r"^([ \t]*)([#>*+~-]|```|\d+[.)])", re.MULTILINE)


def block_children(block: dict) -> list[str]:
    if block["block_type"] == 31:
        return block.get("table", {}).get("cells") or block.get("children", [])
    return block.get("children", [])


def image_token(image: object) -> str | None:
    """A Docx image contains a media token or an explicit empty slot. None means malformed."""
    if not isinstance(image, dict):
        return None
    token = image.get("token")
    return token if token == "" or valid_token(token) else None


def valid_block_payload(block: dict) -> bool:
    """Distinguish an empty paragraph from missing text or an incomplete media reference."""
    kind = block["block_type"]
    if kind in _TEXT:
        text = block.get(_TEXT[kind])
        if not isinstance(text, dict) or not isinstance(text.get("elements"), list):
            return False
        if not all(_valid_element(element) for element in text["elements"]):
            return False
    if kind == 23:
        data = block.get("file")
        return isinstance(data, dict) and valid_token(data.get("token"))
    if kind == 27:
        return image_token(block.get("image")) is not None
    return True


def _valid_element(element: object) -> bool:
    if not isinstance(element, dict) or not element:
        return False
    for key, data in element.items():
        if key not in {"text_run", "equation", "mention_user", "mention_doc", "inline_file", "file", "reminder"}:
            continue
        if not isinstance(data, dict):
            return False
        if key in ("text_run", "equation") and not isinstance(data.get("content"), str):
            return False
        if key == "mention_user" and not (isinstance(data.get("user_id"), str) and data["user_id"].strip()):
            return False
        if key in ("file", "inline_file") and not valid_token(file_token(data)):
            return False
        if key == "mention_doc" and not any(data.get(field) for field in ("title", "url", "token")):
            return False
        if key == "reminder" and not any(data.get(field) for field in ("expire_time", "text", "content")):
            return False
    return True


def objects(value: object) -> Iterator[dict]:
    """Walk inline data too, including text inside unfamiliar block types."""
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


def file_token(file: dict) -> str:
    return file.get("file_token") or file.get("token") or ""


def _escape(text: str) -> str:
    def escape(match: re.Match) -> str:
        marker = match[2]
        if marker[0].isdigit():
            return match[1] + marker[:-1] + "\\" + marker[-1]
        return match[1] + "\\" + marker

    return _LEADING.sub(escape, text).replace("<", r"\<")


def _link(label: str, url: str) -> str:
    if not url:
        return label
    if re.match(r"https?%3a", url, re.I):
        url = unquote(url)
    address = url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
    label = label.replace("[", r"\[").replace("]", r"\]")
    return f"[{label or address}]({address})"


def _image(token: str, caption: str = "") -> str:
    if not token:
        return f"*[Image unavailable]* {_escape(caption)}".rstrip()
    return "!" + _link(_escape(caption or "image"), f"feishu:media/{token}")


def _code(text: str, *, block: bool = False) -> str:
    width = max((len(run) + 1 for run in re.findall(r"`+", text)), default=1)
    fence = "`" * max(3 if block else 1, width)
    pad = "\n" if block else " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _rich_text(run: dict) -> str:
    text = run["content"]
    style = run.get("text_element_style") or {}
    text = _code(text) if style.get("inline_code") else _escape(text)
    for key, marker in (("bold", "**"), ("italic", "*"), ("strikethrough", "~~")):
        if style.get(key) and text.strip():
            text = text.replace(text.strip(), marker + text.strip() + marker)
    return _link(text, (style.get("link") or {}).get("url", ""))


def _visible(value: object, names: dict) -> Iterator[str]:
    """Readable fields independent of layout, including labels and link destinations."""
    if isinstance(value, list):
        for child in value:
            yield from _visible(child, names)
    elif isinstance(value, dict):
        for key, child in value.items():
            if key in ("style", "merge_info"):
                continue
            if isinstance(child, str) and key in _VISIBLE:
                yield unquote(child) if key == "url" and re.match(r"https?%3a", child, re.I) else child
            elif key == "mention_user" and isinstance(child, dict):
                user = child.get("user_id", "")
                yield "@" + names.get(user, f"user:{user}")
            elif isinstance(child, (dict, list)):
                yield from _visible(child, names)


def _keeps(plain: str, markdown: str) -> bool:
    words = Counter(re.findall(r"[^\W_]+", plain.casefold()))
    found = re.findall(r"[^\W_]+", markdown.casefold())
    missing = words - Counter(found)
    if not missing:
        return True
    # Adjacent runs may join a word split by a style boundary.
    joined = "".join(found)
    return all(joined.count(word) >= words[word] for word in missing)


def _table(table: dict, cells: list[str]) -> str:
    props = table["property"]
    rows, cols = props["row_size"], props["column_size"]
    spans = props.get("merge_info") or []
    if rows <= 0 or cols <= 0 or rows * cols != len(cells):
        raise ValueError("Inconsistent Docx table dimensions")
    expanded = [""] * len(cells)
    for index, cell in enumerate(cells):
        if expanded[index]:
            continue
        row, col = divmod(index, cols)
        span = spans[index] if index < len(spans) else {}
        text = " ".join(cell.split()).replace("|", r"\|")
        for y in range(row, min(rows, row + (span.get("row_span") or 1))):
            for x in range(col, min(cols, col + (span.get("col_span") or 1))):
                expanded[y * cols + x] = text
    lines = ["| " + " | ".join(expanded[i : i + cols]) + " |" for i in range(0, len(cells), cols)]
    lines.insert(1, "| " + " | ".join(["---"] * cols) + " |")
    return "\n".join(lines)


class _Page:
    def __init__(self, envelope: dict) -> None:
        self.blocks = {block["block_id"]: block for block in envelope["blocks"]}
        self.page_id = next(key for key, block in self.blocks.items() if block["block_type"] == 1)
        self.names = envelope.get("mention_names", {})
        self.files = {
            file_token(block["file"]): block["file"]["name"]
            for block in self.blocks.values()
            if block["block_type"] == 23 and block.get("file", {}).get("name")
        }

    def file_link(self, file: dict) -> str:
        token = file_token(file)
        name = file.get("name") or self.files.get(token, "file")
        return _link(_escape(name), f"feishu:media/{token}") if token else _escape(name)

    def inline(self, element: dict) -> str:
        if "text_run" in element:
            return _rich_text(element["text_run"])
        if doc := element.get("mention_doc"):
            return _link(_escape(doc.get("title", "")), doc.get("url", "")) or doc.get("token", "")
        if formula := element.get("equation"):
            return f"${formula['content']}$"
        if reminder := element.get("reminder"):
            if reminder.get("expire_time"):
                try:
                    when = datetime.fromtimestamp(int(reminder["expire_time"]) / 1000, timezone.utc)
                except (ValueError, OverflowError, OSError, TypeError):
                    return str(reminder["expire_time"])
                return when.strftime("%Y-%m-%d" if reminder.get("is_whole_day") else "%Y-%m-%d %H:%M UTC")
        if file := element.get("inline_file") or element.get("file"):
            return self.file_link(file)
        return _escape(" ".join(_visible(element, self.names))) or "*[Inline content]*"

    def paragraph(self, elements: list[dict]) -> str:
        # A list marker or fence can straddle adjacent text runs.
        text = "".join(self.inline(element) for element in elements)
        text = re.sub(r"^([ \t]*\d+)([.)])", r"\1\\\2", text, flags=re.M)
        return re.sub(r"^([ \t]*)(`{3,})", r"\1\\\2", text, flags=re.M)

    def plain(self, block: dict) -> str:
        """Retain addresses and readable dates even when the block's layout is unknown."""
        parts = [_escape(line) for line in _visible(block, self.names)]
        for value in objects(block):
            if file := value.get("file") or value.get("inline_file"):
                if isinstance(file, dict) and file_token(file):
                    parts.append(self.file_link(file))
            if isinstance(value.get("reminder"), dict) and value["reminder"].get("expire_time"):
                parts.append(self.inline({"reminder": value["reminder"]}))
            if (token := image_token(value.get("image"))) is not None:
                parts.append(_image(token))
        return "\n".join(parts)

    def render(self, block: dict, children: list[str]) -> str:
        kind = block["block_type"]
        body = "\n\n".join(child for child in children if child)
        text = block.get(_TEXT.get(kind, ""), {})
        elements = text.get("elements", [])
        style = text.get("style") or {}
        if kind == 14:
            code = "".join(e["text_run"]["content"] if "text_run" in e else self.inline(e) for e in elements)
            own = _code(code, block=True)
        elif kind in _TEXT:
            own = self.paragraph(elements)
            if 3 <= kind <= 11:
                own = "#" * min(6, kind - 2) + " " + own
            elif kind in (12, 13, 17):
                seq = str(style.get("sequence", "1"))
                marker = {
                    12: "-",
                    13: (seq if seq.isdigit() else "1") + ".",
                    17: "- [x]" if style.get("done") else "- [ ]",
                }[kind]
                own = marker + " " + own
                body = indent(body, " " * (len(marker) + 1 if kind == 13 else 2))
            elif kind == 15:
                return _quote(_join(own, body))
        elif kind == 19:
            callout = block.get("callout", {})
            title = callout.get("title", "")
            label = bold_label("Callout", _escape(title))
            own = self.paragraph(callout.get("elements", []))
            return LabelledContainer(label, _join(own, body)).block()
        elif kind == 22:
            own = "---"
        elif kind == 23:
            own = self.file_link(block["file"])
        elif kind == 27:
            image = block["image"]
            caption = (image.get("caption") or {}).get("content") or ""
            own = _image(image["token"], caption)
        elif kind == 31:
            return _table(block["table"], children)
        elif kind == 34:
            return _quote(body)
        elif kind in (24, 25, 32, 48, 49):
            return body
        else:
            name = next((k for k, v in block.items() if isinstance(v, dict)), "block")
            label = "Whiteboard" if kind == 43 or name == "board" else name.replace("_", " ").capitalize()
            visible = self.plain(block)
            return _join(visible, body, f"*[{label}]*")
        return _join(own, body)

    def convert(self, root: str, seen: set[str]) -> str:
        """Postorder traversal keeps deep trees and cyclic child references bounded."""
        stack = [(root, False)]
        rendered = {}
        while stack:
            key, ready = stack.pop()
            block = self.blocks[key]
            if not ready:
                if key in seen or block["block_type"] in _NAVIGATION:
                    continue
                seen.add(key)
                stack.append((key, True))
                stack.extend((child, False) for child in reversed(block_children(block)))
                continue
            children = [rendered.pop(child, "") for child in block_children(block)]
            plain = _join(*_visible(block, self.names), *children)
            try:
                output = self.render(block, children)
                if _keeps(plain, output):
                    rendered[key] = output
                    continue
            except (KeyError, ValueError, AttributeError, TypeError, IndexError, OverflowError, OSError):
                pass
            logger.warning("Feishu page %s block %s (%s) read as plain text", self.page_id, key, block["block_type"])
            rendered[key] = _join(self.plain(block), *children)
        return rendered.get(root, "")


def _join(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part.strip())


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def feishu_markdown(envelope: dict) -> str:
    """The page title belongs to the Unit. Only its children form the body."""
    page = _Page(envelope)
    seen = {page.page_id}
    return _join(*(page.convert(key, seen) for key in block_children(page.blocks[page.page_id])))
