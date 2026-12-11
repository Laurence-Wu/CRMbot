from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser

from markdown_it import MarkdownIt

from .source_links import safe_http_url

_MARKDOWN = MarkdownIt("commonmark", {"html": False, "breaks": True, "linkify": True}).enable(
    ["linkify", "table", "strikethrough"]
)
_MARKDOWN.validateLink = safe_http_url
_BLOCK_PREFIX = re.compile(r"(?:#{1,6}[ \t]+|[-+*>][ \t]+|[0-9]{1,9}[.)][ \t]+|`{3,}|~{3,}|\|)")


def starts_markdown_block(text: str) -> bool:
    return _BLOCK_PREFIX.match(text.lstrip()) is not None


def beeper_reply_text(text: str) -> str:
    body = text.removeprefix("\u200b").lstrip("\n")
    separator = "\n\n" if starts_markdown_block(body) else ""
    return f"\u200b{separator}{body}"


def _image_label(tokens, index, options, env):
    return escape(tokens[index].content)


_MARKDOWN.renderer.rules["image"] = _image_label


class _PlainBody(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.link: tuple[str, int] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.link = (dict(attrs).get("href") or "", len(self.parts))
        elif tag == "li":
            self.parts.append("- ")
        elif tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            url, start = self.link
            if url and "".join(self.parts[start:]).strip() != url:
                self.parts.append(f" ({url})")
            self.link = None
        elif tag in ("td", "th"):
            self.parts.append("  ")

    def handle_data(self, text):
        self.parts.append(text)


def render_matrix_message(text: str) -> dict[str, str]:
    """Render safe Markdown and preserve a plain-text fallback with usable URLs."""
    formatted = _MARKDOWN.render(text).strip()
    plain = _PlainBody()
    plain.feed(formatted)
    plain.close()
    return {
        "msgtype": "m.text",
        "body": "".join(plain.parts).strip(),
        "format": "org.matrix.custom.html",
        "formatted_body": formatted,
    }
