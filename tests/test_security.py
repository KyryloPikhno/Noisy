"""Regression tests for the security hardening of the crawler.

Every security control has tests here: the http/https-only scheme policy,
rejection of embedded credentials, the public-destination policy (IP
literals, DNS pre-flight answers and the connect-time socket check that
defeats DNS rebinding), per-hop redirect validation, the optional domain
allowlist, configuration validation, robots.txt handling, TLS verification
and log redaction. No test touches the real network: HTTP is mocked or
served by a local loopback server, and the conftest guard blocks everything
else.
"""

from __future__ import annotations

import logging
import socket
import time
from http.cookiejar import DefaultCookiePolicy
from typing import Any
from unittest import mock
from urllib.parse import urlparse

import pytest
import requests
from test_integration import LocalSite, run_crawl
from test_integration import make_crawler as make_integration_crawler

import noisy
from noisy import http_client


def make_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "max_depth": 25,
        "min_sleep": 0,
        "max_sleep": 1,
        "timeout": False,
        "root_urls": ["http://example.com"],
        "blacklisted_urls": ["https://blocked.example"],
        "user_agents": ["test-agent"],
    }
    config.update(overrides)
    return config


def make_crawler(*, allow_non_public: bool = False, **overrides: Any) -> noisy.Crawler:
    crawler = noisy.Crawler(allow_non_public_destinations=allow_non_public)
    crawler.set_config(make_config(**overrides))
    return crawler


def make_response(
    content: bytes = b"",
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    url: str | None = None,
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = content
    response._content_consumed = True  # lets iter_content() replay the canned body
    response.headers["Content-Type"] = "text/html"
    for key, value in (headers or {}).items():
        response.headers[key] = value
    if url is not None:
        response.url = url
    return response


def make_redirect(location: str) -> requests.Response:
    return make_response(status_code=302, headers={"Location": location})


def addrinfo(*addresses: str) -> list[tuple]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 80)) for address in addresses]


@pytest.fixture
def site():
    with LocalSite() as local_site:
        yield local_site


class TestPublicAddressPolicy:
    @pytest.mark.parametrize(
        "address",
        [
            "93.184.216.34",  # ordinary public IPv4
            "8.8.8.8",
            "2606:4700::1111",  # ordinary public IPv6
            "::ffff:93.184.216.34",  # IPv4-mapped form of a public address
        ],
    )
    def test_public_addresses_are_accepted(self, address: str):
        assert noisy.security.is_public_address(address)

    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",  # loopback
            "127.8.9.10",
            "10.0.0.1",  # RFC 1918 private
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",  # link-local (cloud metadata service)
            "100.64.0.1",  # carrier-grade NAT
            "0.0.0.0",  # unspecified
            "224.0.0.1",  # multicast
            "240.0.0.1",  # reserved
            "192.0.2.1",  # TEST-NET-1
            "::1",  # IPv6 loopback
            "::",  # IPv6 unspecified
            "fe80::1",  # IPv6 link-local
            "fe80::1%eth0",  # zone suffixes are handled
            "fc00::1",  # unique local
            "ff02::1",  # multicast
            "::ffff:127.0.0.1",  # IPv4-mapped loopback
            "::ffff:10.0.0.5",  # IPv4-mapped private
            "2002:a00:1::",  # 6to4 embedding 10.0.0.1
            "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo embedding 192.0.2.45
            "not-an-ip",
            "",
        ],
    )
    def test_non_public_addresses_are_rejected(self, address: str):
        assert not noisy.security.is_public_address(address)


class TestUrlStructurePolicy:
    @pytest.mark.parametrize(
        "url",
        [
            "ftp://files.example.com/pub",  # only http/https may generate traffic
            "file:///etc/passwd",
            "ws://example.com/socket",
            "gopher://example.com/",
            "data:text/html,<b>x</b>",
            "javascript:void(0)",
            "http://user:password@example.com/",  # embedded credentials
            "http://user@example.com/",
            "https://:secret@example.com/",
            "http://example.com:99999/",  # invalid port
            "http://exa mple.com/",  # whitespace in hostname
            "http:///path-without-host",
            "http://[broken-ipv6/",
        ],
    )
    def test_structurally_unacceptable_urls_are_invalid(self, url: str):
        assert not noisy.Crawler._is_valid_url(url)

    def test_ordinary_http_and_https_urls_are_valid(self):
        assert noisy.Crawler._is_valid_url("http://example.com")
        assert noisy.Crawler._is_valid_url("https://example.com:8443/path?q=1")

    def test_request_refuses_credentials_and_does_not_leak_them(self):
        crawler = make_crawler()
        with (
            mock.patch.object(crawler._session, "get") as mock_get,
            pytest.raises(noisy.BlockedRequestError) as exc_info,
        ):
            crawler._request("https://user:hunter2@example.com/path")
        mock_get.assert_not_called()
        assert "hunter2" not in str(exc_info.value)

    def test_request_refuses_non_http_schemes(self):
        crawler = make_crawler()
        with (
            mock.patch.object(crawler._session, "get") as mock_get,
            pytest.raises(noisy.BlockedRequestError, match="only http and https"),
        ):
            crawler._request("ftp://files.example.com/pub")
        mock_get.assert_not_called()


class TestLinkFiltering:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/",
            "http://10.0.0.1/x",
            "http://192.168.1.1/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://[fe80::1]/",
            "http://0.0.0.0/",
        ],
    )
    def test_non_public_ip_literals_are_filtered_from_links(self, url: str):
        assert not make_crawler()._should_accept_url(url)

    def test_public_ip_literals_and_hostnames_are_accepted(self):
        crawler = make_crawler()
        assert crawler._should_accept_url("http://93.184.216.34/")
        assert crawler._should_accept_url("https://example.com/page")

    def test_the_test_only_escape_hatch_admits_loopback_links(self):
        crawler = make_crawler(allow_non_public=True)
        assert crawler._should_accept_url("http://127.0.0.1:8000/")

    def test_extracted_links_to_internal_hosts_are_dropped(self):
        crawler = make_crawler()
        body = (
            b'<a href="http://10.0.0.1/router">internal</a>'
            b'<a href="https://ok.example/page">fine</a>'
            b'<a href="ftp://ok.example/file">wrong scheme</a>'
            b'<a href="https://user:pw@ok.example/x">credentials</a>'
        )
        assert crawler._extract_urls(body, "https://example.com") == ["https://ok.example/page"]


class TestDnsPreflight:
    def test_private_dns_answer_blocks_before_any_connection(self):
        crawler = make_crawler()
        with (
            mock.patch("noisy.security.socket.getaddrinfo", return_value=addrinfo("10.0.0.5")),
            mock.patch.object(crawler._session, "get") as mock_get,
            pytest.raises(noisy.BlockedRequestError, match="non-public"),
        ):
            crawler._request("http://internal.example/")
        mock_get.assert_not_called()

    def test_a_single_private_answer_among_public_ones_blocks(self):
        crawler = make_crawler()
        with (
            mock.patch("noisy.security.socket.getaddrinfo", return_value=addrinfo("93.184.216.34", "127.0.0.1")),
            mock.patch.object(crawler._session, "get") as mock_get,
            pytest.raises(noisy.BlockedRequestError, match="non-public"),
        ):
            crawler._request("http://half-internal.example/")
        mock_get.assert_not_called()

    def test_failed_resolution_is_a_connection_error_not_a_block(self):
        crawler = make_crawler()
        with (
            mock.patch("noisy.security.socket.getaddrinfo", side_effect=socket.gaierror("NXDOMAIN")),
            pytest.raises(requests.exceptions.ConnectionError, match="DNS resolution failed"),
        ):
            crawler._request("http://nxdomain.example/")

    def test_empty_resolution_is_refused(self):
        crawler = make_crawler()
        with (
            mock.patch("noisy.security.socket.getaddrinfo", return_value=[]),
            pytest.raises(requests.exceptions.ConnectionError, match="no addresses"),
        ):
            crawler._request("http://empty.example/")

    def test_public_resolution_proceeds_to_the_request(self):
        crawler = make_crawler()
        crawler._robots_allows = mock.Mock(return_value=True)
        response = make_response(b"<html>ok</html>")
        with (
            mock.patch("noisy.security.socket.getaddrinfo", return_value=addrinfo("93.184.216.34")),
            mock.patch.object(crawler._session, "get", return_value=response) as mock_get,
        ):
            result = crawler._request("http://fine.example/")
        mock_get.assert_called_once()
        assert result.content == b"<html>ok</html>"


class TestConnectTimeGuard:
    """The socket-level check: whatever DNS said earlier, a connection whose
    actual peer is non-public is refused before TLS or HTTP happen."""

    def test_guarded_connection_refuses_a_loopback_peer(self, site: LocalSite):
        port = urlparse(site.base_url).port
        connection = http_client.PublicOnlyHTTPConnection(host="127.0.0.1", port=port)
        try:
            with pytest.raises(noisy.BlockedRequestError, match="non-public"):
                connection.connect()
        finally:
            connection.close()
        assert site.requests == []  # nothing reached the server

    def test_dns_rebinding_is_caught_at_connect_time(self, site: LocalSite):
        # simulate a true rebinding attack: the request-level pre-flight is
        # bypassed (as if that DNS answer had been public), the connection's
        # own pre-connect DNS check also sees a public answer, yet the
        # resolver's answer flips to loopback for the connection itself,
        # which the post-connect socket check refuses
        port = urlparse(site.base_url).port
        site.add_page("/", "<html>internal</html>")
        crawler = make_crawler()
        crawler._robots_allows = mock.Mock(return_value=True)
        public_answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        rebound_answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        with (
            mock.patch.object(crawler, "_ensure_public_destination"),  # "DNS said public"
            mock.patch("socket.getaddrinfo", side_effect=[public_answer, rebound_answer]),
            pytest.raises(requests.exceptions.ConnectionError),
        ):
            crawler._request(f"http://rebound.example:{port}/")
        assert site.requests == []  # no HTTP request ever reached the server

    def test_non_public_literal_targets_are_refused_before_any_tcp_packet(self):
        connection = http_client.PublicOnlyHTTPConnection(host="10.0.0.1", port=80)
        with (
            mock.patch.object(http_client.HTTPConnection, "_new_conn", side_effect=AssertionError("TCP was attempted")),
            pytest.raises(noisy.BlockedRequestError, match="non-public"),
        ):
            connection._new_conn()

    def test_loopback_name_targets_are_refused_before_any_tcp_packet(self):
        connection = http_client.PublicOnlyHTTPSConnection(host="localhost", port=443)
        with (
            mock.patch.object(http_client.HTTPConnection, "_new_conn", side_effect=AssertionError("TCP was attempted")),
            pytest.raises(noisy.BlockedRequestError, match="loopback"),
        ):
            connection._new_conn()

    def test_hostnames_resolving_to_private_addresses_are_refused_before_any_tcp_packet(self):
        # the connection-level DNS check rejects a prohibited destination
        # before the TCP connection is even attempted
        connection = http_client.PublicOnlyHTTPConnection(host="internal.example", port=80)
        with (
            mock.patch("noisy.security.socket.getaddrinfo", return_value=addrinfo("10.0.0.5")),
            mock.patch.object(http_client.HTTPConnection, "_new_conn", side_effect=AssertionError("TCP was attempted")),
            pytest.raises(noisy.BlockedRequestError, match="non-public"),
        ):
            connection._new_conn()

    def test_https_post_connect_check_still_runs_for_hostname_targets(self):
        # a hostname whose DNS answers look public passes the pre-connect
        # checks, so the socket that comes back from the actual connection
        # must still have its peer validated
        connection = http_client.PublicOnlyHTTPSConnection(host="rebound.example", port=443)
        fake_sock = mock.Mock()
        fake_sock.getpeername.return_value = ("127.0.0.1", 443)
        with (
            mock.patch("noisy.security.socket.getaddrinfo", return_value=addrinfo("93.184.216.34")),
            mock.patch.object(http_client.HTTPConnection, "_new_conn", return_value=fake_sock),
            pytest.raises(noisy.BlockedRequestError, match="non-public"),
        ):
            connection._new_conn()
        fake_sock.close.assert_called_once()

    def test_public_and_hostname_targets_pass_the_preconnect_check(self):
        noisy.security.refuse_non_public_target_before_connect("93.184.216.34", 80)  # must not raise
        noisy.security.refuse_non_public_target_before_connect("[2606:4700::1111]", 443)  # brackets are handled
        with mock.patch("noisy.security.socket.getaddrinfo", return_value=addrinfo("93.184.216.34")):
            noisy.security.refuse_non_public_target_before_connect("example.com", 80)  # public DNS answers pass
        with mock.patch("noisy.security.socket.getaddrinfo", side_effect=socket.gaierror("NXDOMAIN")):
            # resolution failures defer to the transport's own error handling
            noisy.security.refuse_non_public_target_before_connect("nxdomain.example", 80)

    def test_https_connections_are_guarded_before_the_tls_handshake(self, site: LocalSite):
        # _new_conn creates the raw TCP socket, before any TLS handshake, so
        # the peer check for https URLs runs against the plain socket
        port = urlparse(site.base_url).port
        connection = http_client.PublicOnlyHTTPSConnection(host="127.0.0.1", port=port)
        try:
            with pytest.raises(noisy.BlockedRequestError, match="non-public"):
                connection._new_conn()
        finally:
            connection.close()
        assert site.requests == []

    def test_a_socket_with_a_public_peer_is_passed_through(self):
        sock = mock.Mock()
        sock.getpeername.return_value = ("93.184.216.34", 80)
        assert noisy.security.ensure_socket_is_public(sock) is sock
        sock.close.assert_not_called()

    def test_a_socket_without_an_identifiable_peer_is_refused(self):
        sock = mock.Mock()
        sock.getpeername.side_effect = OSError("transport endpoint is not connected")
        with pytest.raises(noisy.BlockedRequestError, match="peer address"):
            noisy.security.ensure_socket_is_public(sock)
        sock.close.assert_called_once()

    def test_a_non_tuple_peer_is_refused(self):
        sock = mock.Mock()
        sock.getpeername.return_value = "/var/run/something.sock"
        with pytest.raises(noisy.BlockedRequestError, match="non-public"):
            noisy.security.ensure_socket_is_public(sock)
        sock.close.assert_called_once()

    def test_production_session_blocks_loopback_outright(self, site: LocalSite):
        crawler = make_crawler()
        with pytest.raises(requests.exceptions.ConnectionError):
            crawler._session.get(f"http://127.0.0.1:{urlparse(site.base_url).port}/", timeout=5)
        assert site.requests == []

    def test_escape_hatch_session_is_isolated_from_production_default(self, site: LocalSite):
        site.add_page("/", "<html>local</html>")
        test_crawler = make_crawler(allow_non_public=True)
        response = test_crawler._session.get(site.base_url + "/", timeout=5)
        assert response.status_code == 200
        # and the production default keeps the guarded adapters
        for prefix in ("http://", "https://"):
            assert isinstance(make_crawler()._session.get_adapter(prefix + "x"), http_client.PublicDestinationAdapter)
            assert not isinstance(test_crawler._session.get_adapter(prefix + "x"), http_client.PublicDestinationAdapter)


class TestRedirectPolicy:
    """Redirects are followed manually and every hop is re-validated. The
    initial URLs here use public IP literals so no DNS lookup is needed."""

    START = "http://93.184.216.34/"

    def make_mocked_crawler(self) -> noisy.Crawler:
        crawler = make_crawler()
        crawler._robots_allows = mock.Mock(return_value=True)
        return crawler

    @pytest.mark.parametrize(
        ("location", "reason"),
        [
            ("ftp://files.example.com/pub", "only http and https"),
            ("http://user:pw@example.com/", "credentials"),
            ("http://127.0.0.1/admin", "non-public"),
            ("http://[::1]/", "non-public"),
            ("https://blocked.example/promo", "blacklisted"),
        ],
    )
    def test_redirects_to_refused_destinations_are_blocked(self, location: str, reason: str):
        crawler = self.make_mocked_crawler()
        with (
            mock.patch.object(crawler._session, "get", return_value=make_redirect(location)) as mock_get,
            pytest.raises(noisy.BlockedRequestError, match=reason),
        ):
            crawler._request(self.START)
        mock_get.assert_called_once()  # the bad hop itself was never fetched

    def test_redirect_chains_are_capped(self):
        crawler = self.make_mocked_crawler()
        with (
            mock.patch.object(crawler._session, "get", return_value=make_redirect("http://93.184.216.34/again")),
            pytest.raises(requests.exceptions.TooManyRedirects),
        ):
            crawler._request(self.START)

    def test_valid_redirects_are_followed_with_relative_locations_resolved(self):
        crawler = self.make_mocked_crawler()
        final = make_response(b"<html>done</html>", url="http://93.184.216.34/next")
        with mock.patch.object(crawler._session, "get", side_effect=[make_redirect("/next"), final]) as mock_get:
            response = crawler._request(self.START)
        assert response.content == b"<html>done</html>"
        assert mock_get.call_count == 2
        assert mock_get.call_args_list[1].args[0] == "http://93.184.216.34/next"
        for call in mock_get.call_args_list:
            assert call.kwargs["allow_redirects"] is False  # hops never bypass validation


class TestAllowlist:
    def test_hosts_outside_the_allowlist_are_filtered(self):
        crawler = make_crawler(root_urls=["https://example.com/"], allowed_domains=["example.com"])
        assert crawler._should_accept_url("https://example.com/page")
        assert crawler._should_accept_url("https://sub.example.com/page")
        assert crawler._should_accept_url("https://EXAMPLE.com/page")
        assert not crawler._should_accept_url("https://evil-example.com/page")
        assert not crawler._should_accept_url("https://example.com.evil.net/page")
        assert not crawler._should_accept_url("https://other.example/")

    def test_requests_outside_the_allowlist_are_blocked_before_dns(self):
        crawler = make_crawler(root_urls=["https://example.com/"], allowed_domains=["example.com"])
        with (
            mock.patch.object(crawler._session, "get") as mock_get,
            pytest.raises(noisy.BlockedRequestError, match="allowed_domains"),
        ):
            crawler._request("https://other.example/")
        mock_get.assert_not_called()

    def test_roots_must_match_the_allowlist(self):
        with pytest.raises(ValueError, match="allowed_domains"):
            make_crawler(root_urls=["https://other.example/"], allowed_domains=["example.com"])

    def test_allowlist_entries_are_normalized(self):
        crawler = make_crawler(root_urls=["https://example.com/"], allowed_domains=["  Example.COM. "])
        assert crawler._config["allowed_domains"] == ["example.com"]

    @pytest.mark.parametrize("entry", ["https://example.com", "example.com/path", "", "user@example.com"])
    def test_allowlist_entries_must_be_bare_hostnames(self, entry: str):
        with pytest.raises(ValueError, match="bare hostnames"):
            make_crawler(allowed_domains=[entry])

    def test_allowlist_errors_do_not_echo_the_entry(self):
        # a malformed entry could carry credentials; the error must not leak it
        with pytest.raises(ValueError) as exc_info:
            make_crawler(allowed_domains=["admin:hunter2@intra.example.com"])
        assert "hunter2" not in str(exc_info.value)

    def test_empty_allowlist_allows_everything(self):
        assert make_crawler(allowed_domains=[])._should_accept_url("https://anything.example/")


class TestConfigValidation:
    @pytest.mark.parametrize("key", ["root_urls", "user_agents", "max_depth", "min_sleep", "max_sleep", "timeout"])
    def test_missing_required_keys_are_reported_by_name(self, key: str):
        config = make_config()
        del config[key]
        with pytest.raises(ValueError, match=key):
            noisy.Crawler().set_config(config)

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"root_urls": "http://example.com"}, "root_urls"),
            ({"root_urls": []}, "root_urls"),
            ({"root_urls": [42]}, "root_urls"),
            ({"root_urls": ["ftp://example.com/"]}, "only http and https"),
            ({"root_urls": ["http://user:pw@example.com/"]}, "credentials"),
            ({"root_urls": ["http://127.0.0.1/"]}, "non-public"),
            ({"root_urls": ["http://[::1]:8080/"]}, "non-public"),
            ({"root_urls": ["not a url"]}, "root_urls"),
            ({"user_agents": []}, "user_agents"),
            ({"user_agents": ["  "]}, "non-empty"),
            ({"user_agents": "agent"}, "user_agents"),
            ({"blacklisted_urls": "nope"}, "blacklisted_urls"),
            ({"min_sleep": -1}, "min_sleep"),
            ({"min_sleep": "3"}, "min_sleep"),
            ({"min_sleep": True}, "min_sleep"),
            ({"min_sleep": 5, "max_sleep": 2}, "must not exceed"),
            ({"max_depth": 0}, "max_depth"),
            ({"max_depth": 2.5}, "max_depth"),
            ({"max_depth": True}, "max_depth"),
            ({"timeout": True}, "timeout"),
            ({"timeout": -3}, "timeout"),
            ({"timeout": "60"}, "timeout"),
            ({"allowed_domains": "example.com"}, "allowed_domains"),
        ],
    )
    def test_invalid_values_are_rejected_with_actionable_messages(self, overrides: dict[str, Any], match: str):
        with pytest.raises(ValueError, match=match):
            noisy.Crawler().set_config(make_config(**overrides))

    def test_error_messages_carry_the_configuration_error_prefix(self):
        with pytest.raises(ValueError, match="configuration error"):
            noisy.Crawler().set_config(make_config(max_depth=0))

    def test_non_dict_configs_are_rejected(self):
        with pytest.raises(ValueError, match="JSON object"):
            noisy.Crawler().set_config(["not", "a", "dict"])  # type: ignore[arg-type]

    def test_unknown_keys_warn_but_are_kept(self, caplog: pytest.LogCaptureFixture):
        config = make_config(click_depth=5)
        with caplog.at_level(logging.WARNING):
            noisy.Crawler().set_config(config)
        assert any("click_depth" in message for message in caplog.messages)
        assert config["click_depth"] == 5

    def test_blacklisted_urls_default_to_an_empty_list(self):
        config = make_config()
        del config["blacklisted_urls"]
        crawler = noisy.Crawler()
        crawler.set_config(config)
        assert crawler._config["blacklisted_urls"] == []

    def test_zero_sleeps_and_equal_bounds_stay_valid(self):
        make_crawler(min_sleep=0, max_sleep=0)  # must not raise

    def test_set_option_rejects_invalid_values_and_keeps_the_config(self):
        crawler = make_crawler()
        with pytest.raises(ValueError, match="timeout"):
            crawler.set_option("timeout", -5)
        assert crawler._config["timeout"] is False

    def test_set_option_accepts_valid_values(self):
        crawler = make_crawler()
        crawler.set_option("timeout", 42)
        assert crawler._config["timeout"] == 42

    def test_escape_hatch_crawlers_accept_loopback_roots(self):
        make_crawler(allow_non_public=True, root_urls=["http://127.0.0.1:1/"])  # must not raise

    def test_config_files_cannot_disable_the_security_policy(self, caplog: pytest.LogCaptureFixture):
        # the escape hatch is a constructor argument only: a config key of the
        # same name is an ignored unknown key and must not weaken anything
        crawler = noisy.Crawler()
        with caplog.at_level(logging.WARNING):
            crawler.set_config(make_config(allow_non_public_destinations=True))
        assert crawler._allow_non_public_destinations is False
        assert not crawler._should_accept_url("http://127.0.0.1/")
        assert any("allow_non_public_destinations" in message for message in caplog.messages)


class TestFailurePacing:
    def test_failed_links_are_paced_not_hammered(self):
        # a page full of dead or refused links must not cause a burst of
        # rapid-fire attempts: every failure pauses at least MIN_FAILURE_PAUSE
        crawler = make_crawler(allow_non_public=True, max_sleep=0)
        crawler._links = ["https://dead.example/a"]
        with (
            mock.patch.object(crawler, "_request", side_effect=requests.exceptions.ConnectionError),
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler._browse_from_links()
        mock_sleep.assert_called_once_with(noisy.MIN_FAILURE_PAUSE)
        assert crawler._links == []


class TestRobots:
    def make_robots_crawler(self) -> noisy.Crawler:
        return make_crawler(allow_non_public=True)

    def allows(self, crawler: noisy.Crawler, url: str) -> bool:
        return crawler._robots_allows(urlparse(url), url)

    def test_disallow_rules_are_honored(self):
        crawler = self.make_robots_crawler()
        robots = make_response(b"User-agent: *\nDisallow: /private\n")
        with mock.patch.object(crawler, "_perform_get", return_value=robots):
            assert not self.allows(crawler, "http://a.example/private/page")
            assert self.allows(crawler, "http://a.example/public")

    def test_missing_robots_means_everything_is_allowed(self):
        crawler = self.make_robots_crawler()
        error = requests.exceptions.HTTPError(response=make_response(status_code=404))
        with mock.patch.object(crawler, "_perform_get", side_effect=error):
            assert self.allows(crawler, "http://a.example/anything")

    @pytest.mark.parametrize(
        "failure",
        [
            requests.exceptions.HTTPError(response=make_response(status_code=500)),
            requests.exceptions.HTTPError(response=make_response(status_code=429)),
            requests.exceptions.HTTPError(),  # no response attached
            requests.exceptions.ConnectionError("unreachable"),
        ],
    )
    def test_unreachable_or_failing_robots_conservatively_disallows(self, failure: Exception):
        crawler = self.make_robots_crawler()
        with mock.patch.object(crawler, "_perform_get", side_effect=failure):
            assert not self.allows(crawler, "http://a.example/anything")

    def test_robots_verdicts_are_cached_per_host(self):
        crawler = self.make_robots_crawler()
        robots = make_response(b"User-agent: *\nDisallow:\n")
        with mock.patch.object(crawler, "_perform_get", return_value=robots) as mock_fetch:
            self.allows(crawler, "http://a.example/one")
            self.allows(crawler, "http://a.example/two")
            self.allows(crawler, "http://b.example/one")
        assert mock_fetch.call_count == 2  # one fetch per distinct host

    def test_robots_cache_is_bounded(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(noisy.robots, "ROBOTS_CACHE_MAX", 2)
        crawler = self.make_robots_crawler()
        robots = make_response(b"User-agent: *\nDisallow:\n")
        with mock.patch.object(crawler, "_perform_get", return_value=robots):
            for host in ("a.example", "b.example", "c.example"):
                self.allows(crawler, f"http://{host}/")
        assert len(crawler._robots._cache) <= 2

    def test_robots_verdicts_expire_after_the_rfc_9309_ttl(self):
        crawler = self.make_robots_crawler()
        robots = make_response(b"User-agent: *\nDisallow:\n")
        now = {"t": 1000.0}
        with (
            mock.patch("noisy.robots.time.monotonic", side_effect=lambda: now["t"]),
            mock.patch.object(crawler, "_perform_get", return_value=robots) as mock_fetch,
        ):
            assert self.allows(crawler, "http://a.example/x")
            assert self.allows(crawler, "http://a.example/x")
            assert mock_fetch.call_count == 1  # fresh verdicts come from the cache
            now["t"] += noisy.ROBOTS_CACHE_TTL + 1
            assert self.allows(crawler, "http://a.example/x")
        assert mock_fetch.call_count == 2  # the stale verdict was re-fetched

    def test_failed_robots_verdicts_are_not_cached(self):
        # a transient outage must not disallow the host for the whole run
        crawler = self.make_robots_crawler()
        with mock.patch.object(
            crawler, "_perform_get", side_effect=requests.exceptions.ConnectionError("down")
        ) as mock_fetch:
            assert not self.allows(crawler, "http://a.example/x")
            assert not self.allows(crawler, "http://a.example/y")
        assert mock_fetch.call_count == 2  # re-checked, not served from cache
        assert crawler._robots._cache == {}

    def test_robots_recovers_after_a_transient_failure(self):
        crawler = self.make_robots_crawler()
        robots = make_response(b"User-agent: *\nDisallow:\n")
        outcomes = [requests.exceptions.ConnectionError("down"), robots]
        with mock.patch.object(crawler, "_perform_get", side_effect=outcomes):
            assert not self.allows(crawler, "http://a.example/x")
            assert self.allows(crawler, "http://a.example/x")

    def test_disallowed_paths_are_never_fetched(self, site: LocalSite):
        site.add_page("/robots.txt", "User-agent: *\nDisallow: /secret\n")
        site.add_root_targeting("/secret?a", "/secret?b")
        crawler = make_integration_crawler(site)
        run_crawl(crawler)

        assert not any(path.startswith("/secret") for path in site.requested_paths)
        assert any("/secret" in url for url in crawler._dead_links)

    def test_robots_is_fetched_once_per_host(self, site: LocalSite):
        site.add_hub_pages()
        run_crawl(make_integration_crawler(site))

        robots_fetches = [path for path in site.requested_paths if path == "/robots.txt"]
        assert len(robots_fetches) == 1
        assert any(path != "/robots.txt" for path in site.requested_paths)


class TestTlsAndSession:
    def test_certificate_verification_is_enabled(self):
        assert noisy.Crawler()._session.verify is True
        assert noisy.Crawler(allow_non_public_destinations=True)._session.verify is True

    def test_close_releases_the_session(self):
        crawler = noisy.Crawler()
        with mock.patch.object(crawler._session, "close") as mock_close:
            crawler.close()
        mock_close.assert_called_once()


class TestLogRedaction:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://user:pw@example.com/path?token=abc#frag", "https://example.com/path?<redacted>"),
            ("https://example.com/plain", "https://example.com/plain"),
            ("http://example.com:8080/x?a=1", "http://example.com:8080/x?<redacted>"),
            ("http://[2606:4700::1111]/x", "http://[2606:4700::1111]/x"),
            ("http://[broken", "<unparsable URL>"),
            ("not a url", "<unparsable URL>"),
            # a URL quoted in the path (web archives, redirectors) has
            # credentials of its own
            (
                "https://archive.example/web/2020/https://alice:hunter2@example.org/x?y=1",
                "https://archive.example/web/2020/https://example.org/x?<redacted>",
            ),
            ("https://proxy.example/fetch/http://user:pa/ss@host/x", "https://proxy.example/fetch/http://<redacted>"),
            ("https://medium.example/@user/post", "https://medium.example/@user/post"),
        ],
    )
    def test_redact_url(self, url: str, expected: str):
        assert noisy.security.redact_url(url) == expected

    def test_visited_urls_are_logged_without_query_strings(self, caplog: pytest.LogCaptureFixture):
        crawler = make_crawler(allow_non_public=True, max_depth=1)
        crawler._robots_allows = mock.Mock(return_value=True)
        crawler._start_time = None
        crawler._links = ["https://a.example/login?session=supersecret"]
        with (
            mock.patch.object(crawler._session, "get", return_value=make_response(b"<html></html>")),
            mock.patch("noisy.crawler.time.sleep"),
            caplog.at_level(logging.DEBUG),
        ):
            crawler._browse_from_links()
        assert "supersecret" not in caplog.text
        assert "https://a.example/login" in caplog.text

    def test_rate_limit_logs_are_redacted(self, caplog: pytest.LogCaptureFixture):
        crawler = make_crawler()
        response = make_response(status_code=429, headers={"Retry-After": "0"}, url="https://a.example/x?key=topsecret")
        with mock.patch("noisy.crawler.time.sleep"), caplog.at_level(logging.INFO):
            crawler._backoff_on_rate_limit(response)
        assert "topsecret" not in caplog.text


class TestRetryAfterForRootUrls:
    def test_a_rate_limited_root_is_backed_off(self):
        crawler = make_crawler(allow_non_public=True)
        crawler._robots_allows = mock.Mock(return_value=True)
        response = make_response(status_code=429, headers={"Retry-After": "2"})
        with (
            mock.patch.object(crawler._session, "get", return_value=response),
            mock.patch.object(crawler, "_is_timeout_reached", side_effect=[False, True]),
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler.crawl()
        assert mock.call(2.0) in mock_sleep.call_args_list  # Retry-After honored for the root itself


class TestProxyGuard:
    def test_http_proxy_pools_are_guarded(self):
        # with an HTTP(S) proxy configured, the socket-level check must still
        # run (it then validates the proxy's own address)
        adapter = http_client.PublicDestinationAdapter()
        manager = adapter.proxy_manager_for("http://93.184.216.34:3128")
        assert manager.pool_classes_by_scheme == http_client.GUARDED_POOL_CLASSES

    def test_socks_proxies_are_refused(self):
        # SOCKS pools need their own connection classes, which cannot be
        # swapped for the guarded ones, so they fail safely instead of
        # running unguarded
        adapter = http_client.PublicDestinationAdapter()
        with pytest.raises(noisy.BlockedRequestError, match="SOCKS"):
            adapter.proxy_manager_for("socks5://93.184.216.34:1080")

    def test_environment_proxies_and_credentials_are_ignored(self):
        # trust_env is off: HTTP(S)_PROXY, .netrc and CA-bundle overrides
        # from the environment cannot reroute or alter the traffic
        for crawler in (noisy.Crawler(), noisy.Crawler(allow_non_public_destinations=True)):
            assert crawler._session.trust_env is False


class TestStatelessCookies:
    def test_sessions_reject_every_cookie(self):
        for crawler in (noisy.Crawler(), noisy.Crawler(allow_non_public_destinations=True)):
            policy = crawler._session.cookies.get_policy()
            assert isinstance(policy, DefaultCookiePolicy)
            assert policy.allowed_domains() == ()

    def test_cookies_are_never_stored_or_replayed(self, site: LocalSite):
        tracking = {"Set-Cookie": "sid=track-me; Path=/"}
        site.add_page("/", '<a href="/a">a</a> <a href="/b">b</a>', headers=tracking)
        site.add_page("/a", '<a href="/">r</a> <a href="/b">b</a>', headers=tracking)
        site.add_page("/b", '<a href="/">r</a> <a href="/a">a</a>', headers=tracking)
        crawler = make_integration_crawler(site)
        run_crawl(crawler)

        assert len(site.requests) > 1
        for _path, headers in site.requests:
            assert "Cookie" not in headers  # nothing was ever replayed
        assert len(crawler._session.cookies) == 0  # and nothing was stored


class TestReservedLoopbackNames:
    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost/",
            "http://localhost:8080/x",
            "http://admin.localhost/",
            "http://LOCALHOST./",
        ],
    )
    def test_localhost_links_are_filtered(self, url: str):
        assert not make_crawler()._should_accept_url(url)

    def test_localhost_roots_are_rejected_at_startup(self):
        with pytest.raises(ValueError, match="non-public"):
            make_crawler(root_urls=["http://localhost:8080/"])

    def test_requests_to_localhost_names_are_blocked_without_dns(self):
        crawler = make_crawler()
        with (
            mock.patch("noisy.security.socket.getaddrinfo") as mock_dns,
            mock.patch.object(crawler._session, "get") as mock_get,
            pytest.raises(noisy.BlockedRequestError, match="loopback"),
        ):
            crawler._request("http://localhost/")
        mock_dns.assert_not_called()
        mock_get.assert_not_called()

    def test_escape_hatch_admits_localhost_names(self):
        crawler = make_crawler(allow_non_public=True)
        assert crawler._should_accept_url("http://localhost:8080/")


class TestTransportLogRedaction:
    def test_urllib3_debug_logs_do_not_leak_query_strings(self, site: LocalSite, caplog: pytest.LogCaptureFixture):
        # regression test against a real local server: urllib3 logs the full
        # request line ("GET /page?token=... HTTP/1.1") at DEBUG level, which
        # must come out redacted
        secret_path = "/page?token=supersecret-value"
        site.add_page(secret_path, "<html>ok</html>")
        crawler = make_integration_crawler(site)
        with caplog.at_level(logging.DEBUG):
            response = crawler._request(site.base_url + secret_path)
        assert response.status_code == 200
        transport_records = [record for record in caplog.records if record.name.startswith("urllib3")]
        assert transport_records, "urllib3 logged nothing; the test lost its subject"
        assert "supersecret-value" not in caplog.text
        assert any("?<redacted>" in record.getMessage() for record in transport_records)

    def test_filter_rewrites_only_matching_records(self):
        log_filter = noisy.security.RedactQueryLogFilter()
        leaky = logging.LogRecord(
            "urllib3.connectionpool",
            logging.DEBUG,
            __file__,
            1,
            '%s://%s "GET %s HTTP/1.1" %s',
            ("http", "a.example:80", "/x?secret=1", 200),
            None,
        )
        assert log_filter.filter(leaky) is True
        assert "secret" not in leaky.getMessage()
        assert "?<redacted>" in leaky.getMessage()

        clean = logging.LogRecord("urllib3", logging.DEBUG, __file__, 1, "connection reset", None, None)
        assert log_filter.filter(clean) is True
        assert clean.getMessage() == "connection reset"

    def test_filter_never_breaks_logging_on_malformed_records(self):
        malformed = logging.LogRecord("urllib3", logging.DEBUG, __file__, 1, "%d", ("not-a-number",), None)
        assert noisy.security.RedactQueryLogFilter().filter(malformed) is True

    def test_installation_is_idempotent(self):
        noisy.security.install_transport_log_redaction()
        noisy.security.install_transport_log_redaction()
        for name in noisy.security.TRANSPORT_LOGGER_NAMES:
            filters = logging.getLogger(name).filters
            assert sum(isinstance(f, noisy.security.RedactQueryLogFilter) for f in filters) == 1


class TestRetryAfterCooldowns:
    def make_cooldown_crawler(self, **overrides: Any) -> noisy.Crawler:
        crawler = make_crawler(allow_non_public=True, **overrides)
        crawler._robots_allows = mock.Mock(return_value=True)
        return crawler

    def test_429_records_the_full_retry_after_as_an_origin_cooldown(self):
        crawler = make_crawler(allow_non_public=True)
        response = make_response(status_code=429, headers={"Retry-After": "3600"}, url="https://a.example/x")
        with mock.patch("noisy.crawler.time.sleep") as mock_sleep:
            crawler._backoff_on_rate_limit(response)
        mock_sleep.assert_called_once_with(noisy.RATE_LIMIT_BACKOFF_CAP)  # the in-line pause stays bounded
        deadline = crawler._origin_cooldowns[("https", "a.example", 443)]
        assert deadline - time.monotonic() > 3000  # but the full duration is remembered

    def test_cooldowns_are_capped_against_hostile_headers(self):
        crawler = make_crawler(allow_non_public=True)
        response = make_response(status_code=429, headers={"Retry-After": "999999"}, url="https://a.example/x")
        with mock.patch("noisy.crawler.time.sleep"):
            crawler._backoff_on_rate_limit(response)
        deadline = crawler._origin_cooldowns[("https", "a.example", 443)]
        assert deadline - time.monotonic() <= noisy.RATE_LIMIT_COOLDOWN_CAP + 1

    def test_cooling_root_is_redirected_to_an_available_root(self):
        healthy = "http://b.example/"
        crawler = self.make_cooldown_crawler(root_urls=["https://a.example/", healthy])
        crawler._origin_cooldowns[("https", "a.example", 443)] = time.monotonic() + 300
        page = make_response(b"<html>no links</html>")
        with (
            mock.patch.object(crawler, "_request", return_value=page) as mock_request,
            mock.patch.object(crawler, "_is_timeout_reached", side_effect=[False, True]),
            mock.patch("noisy.crawler.random.choice", side_effect=lambda seq: seq[0]),
            mock.patch("noisy.crawler.time.sleep"),
        ):
            crawler.crawl()
        mock_request.assert_called_once_with(healthy)  # the unrelated origin keeps being crawled

    def test_crawl_waits_without_requests_while_every_root_is_cooling(self):
        crawler = self.make_cooldown_crawler(root_urls=["https://a.example/"])
        crawler._origin_cooldowns[("https", "a.example", 443)] = time.monotonic() + 300
        with (
            mock.patch.object(crawler, "_request") as mock_request,
            mock.patch.object(crawler, "_is_timeout_reached", side_effect=[False, True]),
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler.crawl()
        mock_request.assert_not_called()
        assert mock_sleep.call_args_list[0].args[0] >= noisy.MIN_FAILURE_PAUSE

    def test_expired_cooldowns_are_dropped(self):
        crawler = self.make_cooldown_crawler()
        crawler._origin_cooldowns[("http", "a.example", 80)] = time.monotonic() - 1
        assert not crawler._is_origin_cooling_down("http://a.example/")
        assert crawler._origin_cooldowns == {}

    def test_urls_without_a_usable_origin_never_cool_down(self):
        crawler = self.make_cooldown_crawler()
        assert crawler._origin_key("http://[broken") is None
        assert crawler._origin_key("not a url") is None
        assert not crawler._is_origin_cooling_down("not a url")
        crawler._record_rate_limit_cooldown("", 60)  # must be a silent no-op
        assert crawler._origin_cooldowns == {}

    def test_cooldown_map_is_bounded_and_purged(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(noisy.crawler, "COOLDOWN_MAX_ENTRIES", 2)
        crawler = self.make_cooldown_crawler()
        crawler._origin_cooldowns[("http", "old.example", 80)] = time.monotonic() - 1  # expired
        for host in ("a.example", "b.example", "c.example"):
            crawler._record_rate_limit_cooldown(f"http://{host}/", 60)
        assert ("http", "old.example", 80) not in crawler._origin_cooldowns
        assert len(crawler._origin_cooldowns) <= 2

    def test_rate_limited_root_is_not_refetched_within_the_cooldown(self, site: LocalSite):
        # real-server regression: a root answering 429 with a long Retry-After
        # is fetched exactly once for the whole run
        site.add_page("/", "<html>slow down</html>", status=429, headers={"Retry-After": "300"})
        crawler = make_integration_crawler(site, timeout=1.5)
        run_crawl(crawler)
        root_fetches = [path for path in site.requested_paths if path == "/"]
        assert len(root_fetches) == 1

    def test_default_ports_share_one_origin(self):
        crawler = self.make_cooldown_crawler()
        assert crawler._origin_key("http://a.example/") == crawler._origin_key("http://a.example:80/x")
        assert crawler._origin_key("https://a.example/") == crawler._origin_key("https://a.example:443/x")
        assert crawler._origin_key("http://a.example/") != crawler._origin_key("http://a.example:8080/")
        assert crawler._origin_key("http://a.example/") != crawler._origin_key("https://a.example/")
        crawler._record_rate_limit_cooldown("http://a.example:80/x", 300)
        assert crawler._is_origin_cooling_down("http://a.example/other")

    def test_a_second_429_never_shortens_an_existing_cooldown(self):
        crawler = self.make_cooldown_crawler()
        crawler._record_rate_limit_cooldown("https://a.example/x", 3000)
        first_deadline = crawler._origin_cooldowns[("https", "a.example", 443)]
        crawler._record_rate_limit_cooldown("https://a.example/y", 1)
        assert crawler._origin_cooldowns[("https", "a.example", 443)] == first_deadline

    def test_a_longer_retry_after_extends_the_cooldown(self):
        crawler = self.make_cooldown_crawler()
        crawler._record_rate_limit_cooldown("https://a.example/x", 1)
        first_deadline = crawler._origin_cooldowns[("https", "a.example", 443)]
        crawler._record_rate_limit_cooldown("https://a.example/y", 3000)
        assert crawler._origin_cooldowns[("https", "a.example", 443)] > first_deadline

    def test_rerecording_an_origin_at_capacity_does_not_evict_another(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(noisy.crawler, "COOLDOWN_MAX_ENTRIES", 2)
        crawler = self.make_cooldown_crawler()
        crawler._record_rate_limit_cooldown("http://a.example/", 60)
        crawler._record_rate_limit_cooldown("http://b.example/", 60)
        crawler._record_rate_limit_cooldown("http://b.example/", 120)  # an update, not an insertion
        assert set(crawler._origin_cooldowns) == {("http", "a.example", 80), ("http", "b.example", 80)}

    def test_requests_to_a_cooling_origin_are_refused_before_any_network_activity(self):
        crawler = self.make_cooldown_crawler()
        crawler._origin_cooldowns[("http", "a.example", 80)] = time.monotonic() + 300
        crawler._session.get = mock.Mock()
        with pytest.raises(noisy.BlockedRequestError, match="left alone"):
            crawler._request("http://a.example/page")
        crawler._session.get.assert_not_called()
        crawler._robots_allows.assert_not_called()  # robots.txt is not fetched either

    def test_redirects_into_a_cooling_origin_are_refused(self):
        crawler = self.make_cooldown_crawler()
        crawler._origin_cooldowns[("http", "cooling.example", 80)] = time.monotonic() + 300
        crawler._session.get = mock.Mock(return_value=make_redirect("http://cooling.example/"))
        with pytest.raises(noisy.BlockedRequestError, match="left alone"):
            crawler._request("http://healthy.example/page")
        crawler._session.get.assert_called_once()  # the first hop only, never the cooling target

    def test_cooling_links_are_skipped_without_blacklisting(self):
        crawler = self.make_cooldown_crawler(max_depth=5)
        crawler._origin_cooldowns[("http", "cooling.example", 80)] = time.monotonic() + 300
        crawler._links = ["http://cooling.example/a"]
        with (
            mock.patch.object(crawler, "_request", side_effect=AssertionError("must not be fetched")),
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler._browse_from_links()
        assert crawler._links == []
        assert "http://cooling.example/a" not in crawler._dead_links
        assert mock_sleep.call_args_list[0].args[0] >= noisy.MIN_FAILURE_PAUSE  # the skip is paced
