"""Labelled containers: how canonical Markdown writes content grouped under a label.

A panel, an admonition, a tab, a collapsible section and a macro with a body
are one thing to a reader: some content, and a label that says what it is.
Canonical Markdown writes each of them the same way, as a block quote whose
first line is the label::

    > **Warning:** Cutoff
    >
    > Submit before Friday.

The Markdown profile reads every block of such a quote under the quote's first
paragraph, so a label governs all of its container's content, including each
row of a table inside it. That makes this form the whole interface between a
Source and the reader: a Source says what the label and the content of its
container are, and nothing after conversion knows which provider's panel, tab
or macro it was.

A Source reaches this module in one of two ways:

- a provider that returns HTML declares its containers to the shared converter
  (:meth:`~apive.pipeline.canonical_markdown.CanonicalMarkdownConverter.labelled_container`),
  which writes them here;
- a provider that returns Markdown or text builds a :class:`LabelledContainer`
  from the label and content it has already converted.

The label is one line of Markdown. :func:`bold_label` writes a kind with an
optional title, or a title alone; :func:`named_label` writes an element known
only by its name and parameters. Both take Markdown, so a caller that holds
plain text escapes it first.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

__all__ = ["ADMONITION_KINDS", "LabelledContainer", "bold_label", "named_label"]

# The words that name an admonition's kind, in a class or in Markdown, and how its label names each.
ADMONITION_KINDS: Mapping[str, str] = MappingProxyType({
    "note": "Note",
    "abstract": "Abstract",
    "summary": "Summary",
    "tldr": "TL;DR",
    "info": "Info",
    "todo": "To do",
    "tip": "Tip",
    "hint": "Hint",
    "important": "Important",
    "success": "Success",
    "check": "Check",
    "done": "Done",
    "question": "Question",
    "help": "Help",
    "faq": "FAQ",
    "warning": "Warning",
    "caution": "Caution",
    "attention": "Attention",
    "failure": "Failure",
    "fail": "Failure",
    "missing": "Missing",
    "danger": "Danger",
    "error": "Error",
    "bug": "Bug",
    "example": "Example",
    "quote": "Quote",
    "cite": "Quote",
    "seealso": "See also",
    "new": "New",
    "highlight": "Highlight",
    "secondary": "Note",
    "primary": "Note",
})


def bold_label(name: str, title: str = "") -> str:
    """A label in bold: ``**Info:** title`` for a kind with a title, ``**Info**`` for a kind or a title alone.

    ``name`` and ``title`` are Markdown. Bold they already carry is not
    doubled, and a title that only repeats the name is not said twice.
    """

    name, title = _unbold(name), _unbold(title)
    return f"**{name}:** {title}" if title and title.lower() != name.lower() else f"**{name}**"


def _unbold(text: str) -> str:
    """``text`` on one line, without bold markers: the label supplies the bold."""

    return " ".join(text.replace("**", "").split())


def named_label(name: str, parameters: Iterable[tuple[str, str]] = ()) -> str:
    """The label of an element known only by its name and parameters: ``*[toc: minLevel=2]*``.

    A parameter without a name reads as its value, and one without a value is
    left out.
    """

    described = ", ".join(f"{key}={value}" if key else value for key, value in parameters if value)
    return f"*[{name}: {described}]*" if described else f"*[{name}]*"


@dataclass(frozen=True, slots=True)
class LabelledContainer:
    """Content under a label: ``label`` is one line of Markdown, ``body`` the content's Markdown blocks."""

    label: str
    body: str = ""

    def __post_init__(self) -> None:
        if not self.label.strip() or "\n" in self.label:
            raise ValueError("a labelled container needs a label of exactly one line")

    def lines(self) -> list[str]:
        """The container as a block quote led by its label, one line per item."""

        body = self.body.strip("\n")
        rows = [self.label, "", *body.split("\n")] if body.strip() else [self.label]
        # A line of the content is quoted as written, so code keeps its trailing spaces.
        return [f"> {row}" if row.strip() else ">" for row in rows]

    def block(self) -> str:
        """The container as one Markdown block."""

        return "\n".join(self.lines())
