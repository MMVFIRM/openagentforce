from __future__ import annotations

import time
from dataclasses import dataclass
from threading import RLock
from typing import Callable
from urllib.parse import urlsplit

import httpx
import jwt


class SalesforceAuthError(RuntimeError):
    pass


@dataclass(frozen=True)
class SalesforceAuthConfig:
    flow: str
    login_url: str = "https://login.salesforce.com"
    client_id: str | None = None
    client_secret: str | None = None
    username: str | None = None
    private_key_pem: str | None = None
    refresh_token: str | None = None
    access_token: str | None = None
    instance_url: str | None = None
    org_id: str | None = None
    scope: str = "api refresh_token"


@dataclass(frozen=True)
class SalesforceToken:
    access_token: str
    instance_url: str
    issued_at: float
    expires_at: float
    org_id: str | None = None

    def valid_for(self, seconds: float = 60.0) -> bool:
        return time.time() + seconds < self.expires_at


class SalesforceTokenManager:
    """Thread-safe OAuth token manager supporting JWT, refresh, client credentials and static tokens."""

    def __init__(self, config: SalesforceAuthConfig, *, transport: httpx.BaseTransport | None = None):
        self.config = config
        self._transport = transport
        self._token: SalesforceToken | None = None
        self._lock = RLock()

    @staticmethod
    def _normalize_login(url: str) -> str:
        parsed=urlsplit(url.rstrip("/"))
        host=(parsed.hostname or "").lower()
        if parsed.scheme!="https" or parsed.username or parsed.password or parsed.port not in {None,443}:
            raise SalesforceAuthError("Salesforce endpoints must use HTTPS without URL credentials or a nonstandard port")
        if host!="salesforce.com" and not host.endswith(".salesforce.com"):
            raise SalesforceAuthError("Salesforce endpoint host must be salesforce.com or a subdomain")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise SalesforceAuthError("Salesforce login and instance URLs must be origins without paths, queries, or fragments")
        return f"https://{host}"

    def _post_token(self, data: dict[str, str]) -> SalesforceToken:
        url = f"{self._normalize_login(self.config.login_url)}/services/oauth2/token"
        with httpx.Client(timeout=20.0, transport=self._transport) as client:
            response = client.post(url, data=data, headers={"Accept": "application/json"})
        if response.status_code >= 400:
            raise SalesforceAuthError(f"Salesforce OAuth failed ({response.status_code}): {response.text[:500]}")
        body = response.json()
        access_token = str(body.get("access_token") or "")
        instance_url = str(body.get("instance_url") or self.config.instance_url or "")
        if not access_token or not instance_url:
            raise SalesforceAuthError("Salesforce OAuth response omitted access_token or instance_url")
        instance_url = self._normalize_login(instance_url)
        issued_ms = int(body.get("issued_at") or int(time.time() * 1000))
        expires_in = int(body.get("expires_in") or 7200)
        org_id = self.config.org_id
        identity = body.get("id")
        if not org_id and isinstance(identity, str):
            parts = identity.rstrip("/").split("/")
            if len(parts) >= 2:
                org_id = parts[-2]
        return SalesforceToken(access_token, instance_url.rstrip("/"), issued_ms / 1000.0, issued_ms / 1000.0 + expires_in, org_id)

    def _jwt_token(self) -> SalesforceToken:
        c = self.config
        if not all([c.client_id, c.username, c.private_key_pem]):
            raise SalesforceAuthError("JWT bearer flow requires client_id, username and private_key_pem")
        now = int(time.time())
        assertion = jwt.encode(
            {"iss": c.client_id, "sub": c.username, "aud": self._normalize_login(c.login_url), "iat": now, "exp": now + 180},
            c.private_key_pem,
            algorithm="RS256",
            headers={"typ": "JWT"},
        )
        return self._post_token({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})

    def _refresh_token(self) -> SalesforceToken:
        c = self.config
        if not all([c.client_id, c.refresh_token]):
            raise SalesforceAuthError("refresh-token flow requires client_id and refresh_token")
        data = {
            "grant_type": "refresh_token", "client_id": str(c.client_id),
            "refresh_token": str(c.refresh_token),
        }
        if c.client_secret:
            data["client_secret"] = c.client_secret
        return self._post_token(data)

    def _client_credentials(self) -> SalesforceToken:
        c = self.config
        if not all([c.client_id, c.client_secret]):
            raise SalesforceAuthError("client-credentials flow requires client_id and client_secret")
        return self._post_token({
            "grant_type": "client_credentials", "client_id": c.client_id,
            "client_secret": c.client_secret,
        })

    def _static(self) -> SalesforceToken:
        c = self.config
        if not c.access_token or not c.instance_url:
            raise SalesforceAuthError("static flow requires access_token and instance_url")
        return SalesforceToken(c.access_token, self._normalize_login(c.instance_url), time.time(), time.time() + 365 * 86400, c.org_id)

    def get_token(self, *, force: bool = False) -> SalesforceToken:
        with self._lock:
            if not force and self._token and self._token.valid_for():
                return self._token
            flow = self.config.flow.lower().replace("-", "_")
            loaders: dict[str, Callable[[], SalesforceToken]] = {
                "jwt": self._jwt_token, "jwt_bearer": self._jwt_token,
                "refresh": self._refresh_token, "refresh_token": self._refresh_token,
                "client_credentials": self._client_credentials, "static": self._static,
                "access_token": self._static,
            }
            try:
                loader = loaders[flow]
            except KeyError as exc:
                raise SalesforceAuthError(f"unsupported Salesforce OAuth flow: {self.config.flow}") from exc
            self._token = loader()
            return self._token
