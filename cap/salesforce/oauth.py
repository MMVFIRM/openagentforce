from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import timedelta, timezone
from urllib.parse import urlencode

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..crypto import put_secret
from ..db import AuditLog, Connector, Environment, SalesforceOAuthAttempt, utcnow
from ..settings import load_settings
from .auth import SalesforceAuthError, SalesforceTokenManager
from .factory import clear_client_cache


@dataclass(frozen=True)
class OAuthStart:
    authorization_url: str
    redirect_uri: str
    expires_at: str


def _encrypt(value: str) -> str:
    return Fernet(load_settings().secret_key).encrypt(value.encode()).decode()


def _decrypt(value: str) -> str:
    return Fernet(load_settings().secret_key).decrypt(value.encode()).decode()


def start_oauth(db: Session, *, tenant_id: int, environment: Environment, connector_name: str, login_url: str, client_id: str, client_secret: str | None, redirect_uri: str, scope: str, api_version: str, actor: str) -> OAuthStart:
    login_url = SalesforceTokenManager._normalize_login(login_url)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(36)
    attempt = SalesforceOAuthAttempt(
        id=secrets.token_hex(24), tenant_id=tenant_id, environment_id=environment.id,
        connector_name=connector_name, state_hash=hashlib.sha256(state.encode()).hexdigest(),
        verifier_encrypted=_encrypt(verifier), login_url=login_url, client_id=client_id,
        client_secret_encrypted=_encrypt(client_secret) if client_secret else None,
        redirect_uri=redirect_uri, scope=scope, api_version=api_version, created_by=actor,
        expires_at=utcnow()+timedelta(minutes=10),
    )
    db.add(attempt); db.commit()
    query = urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
        "scope": scope, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })
    return OAuthStart(f"{login_url}/services/oauth2/authorize?{query}", redirect_uri, attempt.expires_at.isoformat())


def complete_oauth(db: Session, *, state: str, code: str, transport: httpx.BaseTransport | None = None) -> Connector:
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    attempt = db.scalar(select(SalesforceOAuthAttempt).where(SalesforceOAuthAttempt.state_hash==state_hash))
    if attempt is None or attempt.consumed_at is not None:
        raise SalesforceAuthError("OAuth state is invalid or already used")
    expires_at = attempt.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at < utcnow():
        raise SalesforceAuthError("OAuth attempt expired; restart the connection flow")
    data = {
        "grant_type": "authorization_code", "code": code, "client_id": attempt.client_id,
        "redirect_uri": attempt.redirect_uri, "code_verifier": _decrypt(attempt.verifier_encrypted),
    }
    client_secret = _decrypt(attempt.client_secret_encrypted) if attempt.client_secret_encrypted else None
    if client_secret: data["client_secret"] = client_secret
    with httpx.Client(timeout=30, transport=transport) as client:
        response = client.post(f"{attempt.login_url}/services/oauth2/token", data=data, headers={"Accept":"application/json"})
    if response.status_code >= 400:
        raise SalesforceAuthError(f"Salesforce OAuth code exchange failed ({response.status_code}): {response.text[:800]}")
    body = response.json()
    access_token = str(body.get("access_token") or "")
    refresh_token = str(body.get("refresh_token") or "")
    instance_url = str(body.get("instance_url") or "")
    if not access_token or not refresh_token or not instance_url:
        raise SalesforceAuthError("Salesforce did not return an access token, refresh token, and instance URL; verify the api and refresh_token scopes")
    instance_url = SalesforceTokenManager._normalize_login(instance_url)
    identity = str(body.get("id") or "").rstrip("/").split("/")
    org_id = identity[-2] if len(identity)>=2 else None
    refresh_name=f"salesforce:{attempt.connector_name}:refresh_token_secret"
    put_secret(db,attempt.tenant_id,attempt.environment_id,refresh_name,refresh_token)
    secret_name=None
    if client_secret:
        secret_name=f"salesforce:{attempt.connector_name}:client_secret_secret"
        put_secret(db,attempt.tenant_id,attempt.environment_id,secret_name,client_secret)
    config={
        "auth_flow":"refresh_token", "login_url":attempt.login_url, "api_version":attempt.api_version,
        "client_id":attempt.client_id, "instance_url":instance_url, "org_id":org_id,
        "refresh_token_secret":refresh_name, "schema_ttl_seconds":900,
    }
    if secret_name: config["client_secret_secret"]=secret_name
    row=db.scalar(select(Connector).where(Connector.tenant_id==attempt.tenant_id,Connector.environment_id==attempt.environment_id,Connector.name==attempt.connector_name))
    if row is None:
        row=Connector(tenant_id=attempt.tenant_id,environment_id=attempt.environment_id,name=attempt.connector_name,kind="salesforce",system="salesforce",config_json=json.dumps(config,sort_keys=True),enabled=True)
        db.add(row)
    else:
        row.kind="salesforce"; row.system="salesforce"; row.config_json=json.dumps(config,sort_keys=True); row.enabled=True; row.schema_version+=1
    attempt.consumed_at=utcnow()
    db.add(AuditLog(tenant_id=attempt.tenant_id, environment_id=attempt.environment_id, actor=attempt.created_by, action="salesforce.oauth.connected", target_type="connector", target_id=attempt.connector_name, details_json=json.dumps({"org_id": org_id, "instance_url": instance_url}, sort_keys=True)))
    db.commit(); db.refresh(row); clear_client_cache(row.id)
    return row
