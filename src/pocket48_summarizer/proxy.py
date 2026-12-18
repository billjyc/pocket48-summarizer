from __future__ import annotations

import ipaddress
from collections.abc import Iterable

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class TrustedProxyMiddleware:
    """Apply X-Forwarded-* only from explicitly configured proxy addresses.

    An untrusted peer can never change the ASGI scheme or client address with
    request headers. A trusted proxy must send a single, unambiguous value;
    duplicate or comma-joined values are ignored (fail closed to the transport
    scheme).
    """

    def __init__(
        self,
        app,
        *,
        trusted_proxies: Iterable[IPNetwork] = (),
    ) -> None:
        self.app = app
        self.trusted_proxies = tuple(trusted_proxies)

    @staticmethod
    def _peer_trusted(scope, networks: tuple[IPNetwork, ...]) -> bool:
        if not networks:
            return False
        client = scope.get("client")
        if not client:
            return False
        try:
            address = ipaddress.ip_address(client[0])
        except (ValueError, TypeError):
            return False
        return any(address in network for network in networks)

    @staticmethod
    def _header_values(scope, name: bytes) -> list[str]:
        return [
            value.decode("latin-1")
            for key, value in scope.get("headers", [])
            if key.lower() == name
        ]

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and self._peer_trusted(
            scope, self.trusted_proxies
        ):
            updated = dict(scope)
            proto_values = self._header_values(scope, b"x-forwarded-proto")
            if len(proto_values) == 1:
                proto = proto_values[0].strip().lower()
                if proto in {"http", "https"}:
                    updated["scheme"] = proto
            forwarded_for = self._header_values(scope, b"x-forwarded-for")
            if len(forwarded_for) == 1:
                parts = [
                    part.strip() for part in forwarded_for[0].split(",") if part.strip()
                ]
                if parts:
                    try:
                        host = str(ipaddress.ip_address(parts[-1]))
                    except ValueError:
                        pass
                    else:
                        client = scope.get("client")
                        port = client[1] if client and len(client) > 1 else 0
                        updated["client"] = (host, port)
            scope = updated
        await self.app(scope, receive, send)
