from __future__ import annotations

import json
import re
from threading import RLock
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..crypto import get_secret
from ..db import Connector, Environment
from ..settings import load_settings
from .auth import SalesforceAuthConfig, SalesforceTokenManager
from .client import SalesforceClient
from .graph import SalesforceGraphStore
from .schema import SalesforceSchemaCatalog


class SalesforceConnectionError(RuntimeError):
    pass


_SAFE_CONNECTOR=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
_CLIENT_CACHE: dict[tuple[int,int], tuple[SalesforceClient,SalesforceSchemaCatalog,SalesforceGraphStore]] = {}
_CACHE_LOCK=RLock()

def clear_client_cache(connector_id: int | None = None) -> None:
    with _CACHE_LOCK:
        if connector_id is None:
            _CLIENT_CACHE.clear()
        else:
            for key in [key for key in _CLIENT_CACHE if key[0]==connector_id]:
                _CLIENT_CACHE.pop(key,None)


def find_connector(db: Session, tenant_id: int, environment_id: int, name: str) -> Connector:
    row=db.scalar(select(Connector).where(Connector.tenant_id==tenant_id,Connector.environment_id==environment_id,Connector.name==name,Connector.kind=="salesforce",Connector.enabled.is_(True)))
    if row is None: raise SalesforceConnectionError(f"Salesforce connector {name!r} not found")
    return row


def build_client(db: Session, tenant_id: int, environment_id: int, name: str, *, transport: httpx.BaseTransport | None=None) -> tuple[SalesforceClient, SalesforceSchemaCatalog, SalesforceGraphStore]:
    if not _SAFE_CONNECTOR.fullmatch(name):
        raise SalesforceConnectionError("invalid Salesforce connector name")
    row=find_connector(db,tenant_id,environment_id,name)
    cache_key=(row.id,row.schema_version)
    if transport is None:
        with _CACHE_LOCK:
            cached=_CLIENT_CACHE.get(cache_key)
            if cached is not None: return cached
    cfg=json.loads(row.config_json)
    def secret(key: str) -> str | None:
        secret_name=cfg.get(key)
        return get_secret(db,tenant_id,environment_id,secret_name) if secret_name else None
    auth=SalesforceAuthConfig(
        flow=cfg.get("auth_flow","jwt_bearer"), login_url=cfg.get("login_url","https://login.salesforce.com"),
        client_id=cfg.get("client_id"), client_secret=secret("client_secret_secret"), username=cfg.get("username"),
        private_key_pem=secret("private_key_secret"), refresh_token=secret("refresh_token_secret"),
        access_token=secret("access_token_secret"), instance_url=cfg.get("instance_url"), org_id=cfg.get("org_id"),
    )
    manager=SalesforceTokenManager(auth,transport=transport)
    client=SalesforceClient(manager,api_version=cfg.get("api_version","67.0"),transport=transport)
    schema=SalesforceSchemaCatalog(client,ttl_seconds=float(cfg.get("schema_ttl_seconds",900)))
    env=db.get(Environment,environment_id)
    if env is None or env.tenant_id!=tenant_id: raise SalesforceConnectionError("Salesforce environment not found")
    root=load_settings().data_root / "salesforce" / str(tenant_id) / env.name
    graph=SalesforceGraphStore(root / f"{row.id}-{row.name}.db",schema)
    result=(client,schema,graph)
    if transport is None:
        with _CACHE_LOCK:
            for key in [key for key in _CLIENT_CACHE if key[0]==row.id and key!=cache_key]: _CLIENT_CACHE.pop(key,None)
            _CLIENT_CACHE[cache_key]=result
    return result
