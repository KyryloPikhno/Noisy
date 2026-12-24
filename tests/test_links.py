"""Regression tests for HTML link extraction and link normalization.

Each test pins a confirmed bug of the former regex-based extraction (matches
outside hyperlinks, values cut at the first quote character, missed unquoted
or upper-case attributes, undecoded character references, duplicates) or of
link normalization (query strings lost on protocol-relative links, fragments,
stray whitespace). Nothing here touches the network.
"""

from __future__ import annotations

import time
from html.parser import HTMLParser
from typing import Any
from unittest import mock

import pytest
import requests

import noisy
from noisy import links

BASE = "https://example.com/dir/page"


def make_crawler(**overrides: Any) -> noisy.Crawler:
    config: dict[str, Any] = {
        "max_depth": 25,
        "min_sleep": 0,
        "max_sleep": 0,
        "timeout": False,
        "root_urls": ["https://example.com/"],
        "blacklisted_urls": [],
        "user_agents": ["test-agent"],
    }
    config.update(overrides)
    crawler = noisy.Crawler()
    crawler.set_config(config)
    return crawler


def extract(html: str | bytes, base: str = BASE) -> list[str]:
    return make_crawler()._extract_urls(html, base)


class TestOnlyHyperlinksAreExtracted:
    @pytest.mark.parametrize(
        "html",
        [
            '<div data-href="https://example.com/not-a-link">x</div>',
            '<link rel="stylesheet" href="/style.css">',
            '<link rel="icon" href="/favicon.ico">',
            '<base href="https://cdn.example.com/">',
            '<!-- <a href="/commented-out">x</a> -->',
            "<script>var s = '<a href=\"/from-script\">x</a>';</script>",
            '<style>a[href="/from-css"] { color: red }</style>',
            '<p>write href="/in-text" in your markup</p>',
            '<title>How to write <a href="/in-title"></title>',
            '<textarea><a href="/in-textarea">copy me</a></textarea>',
            '<svg><a xlink:href="/svg-only">x</a></svg>',
            '<img src="/image.png" longdesc="/description">',
            '<a nohref="/not-an-href">x</a>',
        ],
    )
    def test_href_text_outside_hyperlinks_is_not_a_link(self, html: str):
        assert extract(html) == []

    def test_anchors_and_image_map_areas_are_hyperlinks(self):
        html = '<a href="/anchor">a</a><map><area shape="rect" href="/area"></map>'
        assert extract(html) == ["https://example.com/anchor", "https://example.com/area"]

    def test_links_after_a_text_only_element_are_still_found(self):
        html = '<title><a href="/no"></title><textarea><a href="/no"></textarea><a href="/yes">y</a>'
        assert extract(html) == ["https://example.com/yes"]

    def test_noscript_content_is_followed(self):
        # the crawler runs no scripts, so the fallback markup is what it sees
        assert extract('<noscript><a href="/fallback">x</a></noscript>') == ["https://example.com/fallback"]

    def test_text_only_tracking_ignores_markup_the_interpreter_still_reports(self):
        # interpreters without the 2025 html.parser fixes report tags inside
        # <title>/<textarea>; the collector must ignore them on its own
        collector = links._HyperlinkCollector()
        collector.handle_starttag("textarea", [])
        collector.handle_starttag("a", [("href", "/inside")])
        collector.handle_endtag("a")
        collector.handle_endtag("textarea")
        collector.handle_starttag("a", [("href", "/outside")])
        assert collector.hrefs == ["/outside"]


class TestAttributeSyntax:
    @pytest.mark.parametrize(
        ("html", "expected"),
        [
            ('<a href="/double">x</a>', "/double"),
            ("<a href='/single'>x</a>", "/single"),
            ("<a href=/unquoted>x</a>", "/unquoted"),
            ("<a class=nav href=/unquoted-later id=x>x</a>", "/unquoted-later"),
            ('<A HREF="/upper">x</A>', "/upper"),
            ('<a href = "/spaced">x</a>', "/spaced"),
            ("<a\n  class='x'\n  href\n  =\n  '/multiline-tag'\n>x</a>", "/multiline-tag"),
            ('<a href="/self-closing"/>', "/self-closing"),
            ('<a href="/it\'s-here">x</a>', "/it's-here"),
            ("<a href='/say-\"hi\"'>x</a>", '/say-"hi"'),
            ('<a title="see href=\'/decoy\'" href="/real">x</a>', "/real"),
            ('<a href="/first" href="/second">x</a>', "/first"),
        ],
    )
    def test_every_attribute_spelling_is_understood(self, html: str, expected: str):
        assert extract(html) == ["https://example.com" + expected]

    def test_a_valueless_href_is_not_a_link(self):
        assert extract('<a href>x</a><a name="anchor">y</a>') == []

    def test_surrounding_whitespace_is_not_part_of_the_link(self):
        assert extract('<a href="  /padded\t\n">x</a>') == ["https://example.com/padded"]


class TestCharacterReferences:
    @pytest.mark.parametrize(
        ("href", "expected"),
        [
            ("/s?a=1&amp;b=2", "/s?a=1&b=2"),
            ("/s?a=1&#38;b=2", "/s?a=1&b=2"),
            ("/s?a=1&#x26;b=2", "/s?a=1&b=2"),
            ("/s?a=1&#38b=2", "/s?a=1&b=2"),
            ("/caf&eacute;", "/café"),
            ("/q?x=&quot;1&quot;", '/q?x="1"'),
            ("/trailing?x=1&amp", "/trailing?x=1&"),
        ],
    )
    def test_character_references_are_decoded(self, href: str, expected: str):
        assert extract(f'<a href="{href}">x</a>') == ["https://example.com" + expected]

    @pytest.mark.parametrize(
        "href",
        [
            # an unescaped "&" in a query string is everywhere on the web; a
            # parameter whose name starts like a legacy entity must survive
            "/s?a=1&region=us",
            "/s?a=1&copy=2&section=3&timestamp=4&currency=usd&param=5&note=6",
            "/s?a=1&lt=4&gt=5&amp=6&quot=7",
            "/s?a=1&notit;=5",
            "/s?a=1&ampersand",
            "/s?a=1&unknown;",
            "/s?a=1&&b=2&",
        ],
    )
    def test_plain_ampersands_in_query_strings_are_left_alone(self, href: str):
        assert extract(f'<a href="{href}">x</a>') == ["https://example.com" + href]

    def test_an_absurd_numeric_reference_cannot_crash_the_extraction(self):
        # int() refuses digit strings this long with a ValueError
        huge = "9" * 5000
        found = extract(f'<p>&#{huge};</p><a href="/a?x=&#{huge};">x</a><a href="/after">y</a>')
        assert len(found) == 2
        assert found[1] == "https://example.com/after"


class TestMalformedHtml:
    def test_stray_markup_characters_in_text_do_not_stop_the_extraction(self):
        html = 'if a < b && c > d &# e; then <a href="/after-text">x</a> < <a href="/after-bracket">y</a>'
        assert extract(html) == ["https://example.com/after-text", "https://example.com/after-bracket"]

    def test_unclosed_elements_are_tolerated(self):
        html = '<div><p><a href="/one">one<a href="/two">two</div></span><a href="/three">'
        assert extract(html) == [f"https://example.com/{name}" for name in ("one", "two", "three")]

    def test_null_bytes_and_binary_noise_are_tolerated(self):
        noise = bytes(range(256)).decode("latin-1")
        assert extract(f'{noise}<a href="/survivor">x</a>{noise}') == ["https://example.com/survivor"]

    @pytest.mark.parametrize(
        "broken",
        [
            "<![x[ ",  # an AssertionError inside html.parser before the 2025 security releases
            "<![",
            "<!-- never closed ",
            "<!DOCTYPE never closed ",
            "<![CDATA[ never closed ",
            "<a href='/never-closed ",
            "<a href=",
            "<",
        ],
    )
    def test_links_before_broken_markup_are_kept(self, broken: str):
        # whatever follows a construct that never ends is part of it, as in a
        # browser; what came before must survive, and nothing may raise
        html = f'<a href="/before">x</a>{broken}<a href="/swallowed">y</a>'
        assert extract(html) == ["https://example.com/before"]

    def test_a_parser_failure_keeps_the_links_found_so_far(self):
        with mock.patch.object(links._HyperlinkCollector, "handle_endtag", side_effect=AssertionError("parser bug")):
            assert links.extract_hrefs('<a href="/kept">x</a><a href="/lost">y</a>') == ["/kept"]

    def test_the_parser_is_fed_but_never_closed(self):
        # HTMLParser.close() re-scans the rest of the document once per
        # unterminated construct on interpreters without the fix for
        # CVE-2025-6069, so a hostile page ("<!--" repeated) would cost
        # minutes of CPU; feeding without closing stays linear everywhere
        with mock.patch.object(HTMLParser, "close") as close_spy:
            assert links.extract_hrefs('<a href="/x">x</a>' + "<!--" * 1000) == ["/x"]
        close_spy.assert_not_called()

    def test_pathological_markup_is_parsed_in_linear_time(self):
        # 1 MiB of unterminated comments took minutes with close(); the bound
        # is generous enough for the slowest CI machine
        started = time.perf_counter()
        assert links.extract_hrefs("<!--" * 262_144) == []
        assert time.perf_counter() - started < 30

    def test_bytes_bodies_are_decoded_before_parsing(self):
        assert extract('<a href="/статья">x</a>'.encode()) == ["https://example.com/статья"]
        assert extract(b'<a href="/\xff">x</a>') == ["https://example.com/ÿ"]  # not UTF-8: Latin-1 fallback


class TestDuplicatesAndSelfReferences:
    def test_a_link_repeated_on_the_page_counts_once(self):
        html = '<a href="/dup">1</a><a href="/other">2</a><a href="/dup">3</a><a href="/dup">4</a>'
        assert extract(html) == ["https://example.com/dup", "https://example.com/other"]

    def test_different_spellings_of_one_url_count_once(self):
        html = (
            '<a href="/dir/target">absolute path</a>'
            '<a href="target">relative</a>'
            '<a href="https://example.com/dir/target">full</a>'
            '<a href="//example.com/dir/target">protocol-relative</a>'
            '<a href="target#section">with a fragment</a>'
        )
        assert extract(html) == ["https://example.com/dir/target"]

    @pytest.mark.parametrize("href", ["", "   ", "#", "#section", " #section "])
    def test_references_to_the_page_itself_are_not_links(self, href: str):
        assert extract(f'<a href="{href}">x</a>') == []

    def test_a_page_repeating_a_single_link_is_a_dead_end(self):
        # two copies of one link used to count as "more than one link to pick
        # from", and the copy left behind kept being retried after the link
        # had been given up on
        crawler = make_crawler(max_depth=5)
        crawler._start_time = time.monotonic()
        crawler._links = ["https://example.com/hub"]
        response = requests.Response()
        response.status_code = 200
        response._content = b'<a href="/only">1</a><a href="/only">2</a><a href="/only">3</a>'
        response.url = "https://example.com/hub"
        with (
            mock.patch.object(crawler, "_request", return_value=response) as mock_request,
            mock.patch("noisy.crawler.time.sleep"),
        ):
            crawler._browse_from_links()
        mock_request.assert_called_once_with("https://example.com/hub")
        assert crawler._links == []


class TestNormalizeLink:
    @pytest.mark.parametrize(
        ("link", "expected"),
        [
            # protocol-relative links used to lose everything after the path
            ("//cdn.example.com/a.js?v=3", "https://cdn.example.com/a.js?v=3"),
            ("//cdn.example.com/p;type=a?q=2&r=3", "https://cdn.example.com/p;type=a?q=2&r=3"),
            ("//cdn.example.com", "https://cdn.example.com"),
            # relative references
            ("/root-relative", "https://example.com/root-relative"),
            ("sibling", "https://example.com/dir/sibling"),
            ("./sibling", "https://example.com/dir/sibling"),
            ("../up", "https://example.com/up"),
            ("../../../beyond-the-root", "https://example.com/beyond-the-root"),
            ("?page=2", "https://example.com/dir/page?page=2"),
            ("sibling?a=1&b=2", "https://example.com/dir/sibling?a=1&b=2"),
            # fragments never reach a server: one resource, one link
            ("sibling#section", "https://example.com/dir/sibling"),
            ("https://other.example/x?q=1#frag", "https://other.example/x?q=1"),
            ("#top", "https://example.com/dir/page"),
            ("", "https://example.com/dir/page"),
            # encoded and non-ASCII characters are passed through untouched
            ("/a%20b/%2F/caf%C3%A9?q=%26", "https://example.com/a%20b/%2F/caf%C3%A9?q=%26"),
            ("/статья?q=é+1", "https://example.com/статья?q=é+1"),
            # tabs and line breaks inside a URL are dropped, as browsers do
            ("/wrapped\n\tpath", "https://example.com/wrappedpath"),
            ("https://other.example/wr\napped", "https://other.example/wrapped"),
            # absolute links
            ("http://other.example/x", "http://other.example/x"),
            ("HTTPS://Other.Example/Path", "https://Other.Example/Path"),
            ("https:same-scheme-relative", "https://example.com/dir/same-scheme-relative"),
        ],
    )
    def test_links_become_absolute_urls(self, link: str, expected: str):
        assert noisy.Crawler._normalize_link(link, BASE) == expected

    def test_protocol_relative_links_keep_the_scheme_of_the_page(self):
        assert noisy.Crawler._normalize_link("//cdn.example.com/x?y=1", "http://example.com/") == (
            "http://cdn.example.com/x?y=1"
        )

    @pytest.mark.parametrize("link", ["http://[invalid", "//[also-invalid/x", "https://[::1/x"])
    def test_unparsable_links_are_dropped(self, link: str):
        assert noisy.Crawler._normalize_link(link, BASE) is None

    @pytest.mark.parametrize("link", ["javascript:void(0)", "mailto:someone@example.com", "tel:+15551234567", "data:,x"])
    def test_other_schemes_are_left_for_the_validity_check_to_reject(self, link: str):
        normalized = noisy.Crawler._normalize_link(link, BASE)
        assert normalized == link
        assert not noisy.Crawler._is_valid_url(normalized)

    @pytest.mark.parametrize(
        "href",
        [
            "http://",
            "http://:80/",
            "http://example.com:99999/",
            "http://example.com:port/",
            "http://exa mple.com/",
            "http://user:secret@example.com/",
            "ftp://example.com/file",
        ],
    )
    def test_malformed_and_refused_urls_never_become_links(self, href: str):
        assert extract(f'<a href="{href}">x</a>') == []

    def test_destination_restrictions_still_apply_to_every_extracted_link(self):
        crawler = make_crawler(blacklisted_urls=["blocked.example"], allowed_domains=["example.com", "blocked.example"])
        html = (
            '<a href="//127.0.0.1/admin?x=1">loopback</a>'
            '<a href="//localhost/x">loopback name</a>'
            '<a href="//10.0.0.8/router">private</a>'
            '<a href="//blocked.example/x?y=1">blacklisted</a>'
            '<a href="//elsewhere.example/x">outside the allowlist</a>'
            '<a href="//sub.example.com/ok?q=1">fine</a>'
        )
        assert crawler._extract_urls(html, BASE) == ["https://sub.example.com/ok?q=1"]
