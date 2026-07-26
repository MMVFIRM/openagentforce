from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import httpx

from .settings import load_settings


class UnsafeDestination(ValueError):
    pass


def _host_allowed(host: str, allowlist: tuple[str, ...]) -> bool:
    h = host.lower().rstrip(".")
    return any(h == x or h.endswith("." + x) for x in allowlist)


def validate_url(url: str) -> str:
    settings = load_settings()
    parsed = urlparse(url)
    if parsed.scheme != "https" and not (settings.allow_private_http and parsed.scheme == "http"):
        raise UnsafeDestination("only HTTPS destinations are allowed")
    if not parsed.hostname or parsed.username or parsed.password:
        raise UnsafeDestination("invalid destination")
    host = parsed.hostname.lower()
    if not _host_allowed(host, settings.http_allowlist):
        raise UnsafeDestination("destination host is not allowlisted")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeDestination("destination DNS resolution failed") from exc
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not settings.allow_private_http and (
            addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast or addr.is_unspecified
        ):
            raise UnsafeDestination(f"destination resolves to blocked address {addr}")
    return url


def request(method: str, url: str, *, headers: dict[str, str] | None = None, json_body=None) -> dict:
    settings = load_settings()
    current = validate_url(url)
    with httpx.Client(timeout=settings.http_timeout_seconds, follow_redirects=False) as client:
        for _ in range(4):
            response = client.request(method.upper(), current, headers=headers, json=json_body)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    break
                current = validate_url(urljoin(current, location))
                continue
            content = response.content
            if len(content) > settings.max_http_response_bytes:
                raise RuntimeError("HTTP response exceeds configured size limit")
            try:
                body = response.json()
            except Exception:
                body = {"text": content.decode("utf-8", errors="replace")}
            return {"status_code": response.status_code, "headers": dict(response.headers), "body": body, "url": str(response.url)}
    raise RuntimeError("too many redirects")
