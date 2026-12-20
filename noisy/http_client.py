"""The guarded HTTP transport: connection classes that refuse non-public
peers, and the hardened requests session built on top of them."""

from __future__ import annotations

import socket
from http.cookiejar import DefaultCookiePolicy
from typing import Any

import requests
from requests.adapters import DEFAULT_POOLBLOCK, HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from noisy.exceptions import BlockedRequestError
from noisy.security import (
    ensure_socket_is_public,
    install_transport_log_redaction,
    refuse_non_public_target_before_connect,
)


class PublicOnlyHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        refuse_non_public_target_before_connect(getattr(self, "_dns_host", self.host), self.port)
        return ensure_socket_is_public(super()._new_conn())


class PublicOnlyHTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        refuse_non_public_target_before_connect(getattr(self, "_dns_host", self.host), self.port)
        return ensure_socket_is_public(super()._new_conn())


class PublicOnlyHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = PublicOnlyHTTPConnection


class PublicOnlyHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = PublicOnlyHTTPSConnection


GUARDED_POOL_CLASSES = {
    "http": PublicOnlyHTTPConnectionPool,
    "https": PublicOnlyHTTPSConnectionPool,
}


class PublicDestinationAdapter(HTTPAdapter):
    """A transport adapter whose connections refuse to talk to non-public
    peer addresses, whatever hostname or DNS answer led to them."""

    def init_poolmanager(
        self, connections: int, maxsize: int, block: bool = DEFAULT_POOLBLOCK, **pool_kwargs: Any
    ) -> None:
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = dict(GUARDED_POOL_CLASSES)

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        # proxied connections must be guarded too: here the socket-level check
        # validates the proxy's own address (the destination is then the
        # proxy's responsibility). SOCKS proxies use dedicated connection
        # classes that cannot be swapped for the guarded ones, so they are
        # refused outright instead of running unguarded.
        if proxy.lower().startswith("socks"):
            raise BlockedRequestError("SOCKS proxies are not supported: their connections cannot be address-checked")
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        manager.pool_classes_by_scheme = dict(GUARDED_POOL_CLASSES)
        return manager


def build_session(*, enforce_public_destinations: bool) -> requests.Session:
    """Builds the HTTP session. TLS certificate verification is always on,
    cookies are never stored (the generated traffic stays stateless and
    cannot be linked together by a tracking cookie), and the environment is
    not trusted: proxy variables, .netrc credentials and CA-bundle overrides
    are ignored, so the environment cannot silently reroute the traffic or
    attach credentials to it."""
    install_transport_log_redaction()
    session = requests.Session()
    session.verify = True  # requests' default, stated explicitly: never disable it
    session.trust_env = False  # ignore HTTP(S)_PROXY, .netrc and CA-bundle environment variables
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))  # reject every cookie
    if enforce_public_destinations:
        adapter = PublicDestinationAdapter()
        session.mount("http://", adapter)
        session.mount("https://", adapter)
    return session
