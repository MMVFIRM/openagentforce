from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Secret, utcnow
from .settings import ConfigurationError, load_settings


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def put_secret(db: Session, tenant_id: int, environment_id: int, name: str, value: str) -> Secret:
    f = Fernet(load_settings().secret_key)
    encrypted = f.encrypt(value.encode("utf-8")).decode("ascii")
    row = db.scalar(select(Secret).where(
        Secret.tenant_id == tenant_id,
        Secret.environment_id == environment_id,
        Secret.name == name,
    ))
    if row is None:
        row = Secret(tenant_id=tenant_id, environment_id=environment_id, name=name, encrypted_value=encrypted)
        db.add(row)
    else:
        row.encrypted_value = encrypted
        row.updated_at = utcnow()
    db.flush()
    return row


def get_secret(db: Session, tenant_id: int, environment_id: int, name: str) -> str:
    row = db.scalar(select(Secret).where(
        Secret.tenant_id == tenant_id,
        Secret.environment_id == environment_id,
        Secret.name == name,
    ))
    if row is None:
        raise KeyError(name)
    return Fernet(load_settings().secret_key).decrypt(row.encrypted_value.encode("ascii")).decode("utf-8")


def _private_key() -> Ed25519PrivateKey:
    raw = load_settings(require_signing=True).bundle_private_key_b64
    try:
        return Ed25519PrivateKey.from_private_bytes(base64.b64decode(raw))
    except Exception as exc:
        raise ConfigurationError("CAP_BUNDLE_PRIVATE_KEY_B64 must contain a raw 32-byte Ed25519 private key") from exc


def _public_key() -> Ed25519PublicKey:
    raw = load_settings(require_signing=True).bundle_public_key_b64
    try:
        return Ed25519PublicKey.from_public_bytes(base64.b64decode(raw))
    except Exception as exc:
        raise ConfigurationError("CAP_BUNDLE_PUBLIC_KEY_B64 must contain a raw 32-byte Ed25519 public key") from exc


def sign_bundle(payload: dict[str, Any], key_id: str = "local-ed25519-v1") -> dict[str, Any]:
    envelope = {
        "format": "cognitive-agent-bundle/v2",
        "issued_at": datetime.now(timezone.utc).isoformat(),
        "key_id": key_id,
        "payload": payload,
    }
    body = canonical_bytes(envelope)
    envelope["sha256"] = hashlib.sha256(body).hexdigest()
    envelope["signature"] = base64.b64encode(_private_key().sign(body)).decode("ascii")
    return envelope


def verify_bundle(envelope: dict[str, Any]) -> dict[str, Any]:
    required = {"format", "issued_at", "key_id", "payload", "sha256", "signature"}
    if not required.issubset(envelope):
        raise ValueError("incomplete signed bundle")
    if envelope["format"] != "cognitive-agent-bundle/v2":
        raise ValueError("unsupported bundle format")
    unsigned = {k: envelope[k] for k in ("format", "issued_at", "key_id", "payload")}
    body = canonical_bytes(unsigned)
    if hashlib.sha256(body).hexdigest() != envelope["sha256"]:
        raise ValueError("bundle checksum mismatch")
    try:
        _public_key().verify(base64.b64decode(envelope["signature"]), body)
    except Exception as exc:
        raise ValueError("bundle signature verification failed") from exc
    return envelope["payload"]
