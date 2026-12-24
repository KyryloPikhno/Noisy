"""HTML link extraction with the standard library's HTML parser.

Only what a visitor could actually follow counts as a link: the "href" of
<a> and <area> elements. An "href" that merely appears in text, a comment, a
script, a style sheet, another attribute or on <link>/<base> is not one.

The parser is driven so that every supported interpreter gives the same
answer: html.parser gained several fixes in the 2025 security releases
(attribute character references, <title>/<textarea> content, malformed
declarations, quadratic end-of-input recovery), and interpreters without
them are still in use.
"""

from __future__ import annotations

import contextlib
import html
import re
from html.entities import html5
from html.parser import HTMLParser

# elements whose "href" is a hyperlink; <link> and <base> also carry one, but
# a style sheet, an icon or a base URL is nothing a visitor would follow
_HYPERLINK_TAGS = frozenset(("a", "area"))
# elements whose content is plain text even when it looks like markup
_TEXT_ONLY_TAGS = frozenset(("title", "textarea"))
_HTML_WHITESPACE = " \t\n\r\f"
# a character reference as it may appear in an attribute value; the digit
# runs are bounded because int() refuses absurdly long digit strings
_CHARACTER_REFERENCE = re.compile(r"&(#[0-9]{1,40}|#[xX][0-9a-fA-F]{1,40}|[a-zA-Z][a-zA-Z0-9]*)[;=]?")


def _decode_reference(match: re.Match[str]) -> str:
    """Decodes one character reference the way the HTML standard asks for in
    attribute values: numeric references always, named ones only when the
    name is exact and not followed by "=" or more letters. That last rule is
    what keeps "?a=1&copy=2&region=3" a query string instead of "©=2®ion=3"."""
    reference = match.group(0)
    if reference.startswith("&#") or (not reference.endswith("=") and reference[1:] in html5):
        return html.unescape(reference)
    return reference


class _HyperlinkCollector(HTMLParser):
    """Collects the decoded, trimmed "href" values of hyperlink elements."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []
        self._text_only_tag: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._text_only_tag is not None:
            # older interpreters report the tags inside <title> and
            # <textarea>, although their content is text
            return
        if tag in _TEXT_ONLY_TAGS:
            self._text_only_tag = tag
        elif tag in _HYPERLINK_TAGS:
            # like browsers, the first of several "href" attributes wins
            href = next((value for name, value in attrs if name == "href"), None)
            if href is not None:
                href = _CHARACTER_REFERENCE.sub(_decode_reference, href).strip(_HTML_WHITESPACE)
                # an empty or fragment-only reference points at the page
                # itself: there is no point in visiting it again
                if href and not href.startswith("#"):
                    self.hrefs.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag == self._text_only_tag:
            self._text_only_tag = None


def extract_hrefs(document: str) -> list[str]:
    """
    Returns the "href" values of the hyperlinks of an HTML document, in
    document order: character references decoded, surrounding whitespace
    removed, empty and fragment-only values left out. Duplicates are kept,
    since only the caller knows which values resolve to the same URL.

    Malformed HTML never raises. A construct that is never terminated (a
    comment, a declaration, a quoted attribute value) swallows the rest of
    the document, as it does in a browser; the links before it are kept.
    :param document: the HTML text
    :return: the href values, possibly relative
    """
    collector = _HyperlinkCollector()
    # AssertionError is what interpreters without the 2025 fixes raise for
    # some malformed "<![" declarations; whatever was found before it counts.
    with contextlib.suppress(AssertionError):
        # Every "&" is escaped first, so the parser hands attribute values
        # back exactly as written and the decoding above is the only one:
        # the parser's own decoding of attribute values differs between
        # interpreter releases, and its decoding of text can raise on an
        # oversized numeric reference.
        #
        # feed() is deliberately not followed by close(): close() re-scans
        # the remaining document once per unterminated construct on
        # interpreters without the fix for CVE-2025-6069, which lets a small
        # hostile page ("<!--" repeated) burn minutes of CPU.
        collector.feed(document.replace("&", "&amp;"))
    return collector.hrefs
