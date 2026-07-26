from __future__ import annotations

import base64
import os

from dotenv import load_dotenv

load_dotenv(override=False)
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet


class ConfigurationError(RuntimeError):
    pass


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    database_url: str
    data_root: Path
    bootstrap_admin_key: str
    production_approval_token: str
    secret_key: bytes
    bundle_private_key_b64: str | None
    bundle_public_key_b64: str | None
    http_allowlist: tuple[str, ...]
    allow_private_http: bool
    max_http_response_bytes: int
    http_timeout_seconds: float


@lru_cache(maxsize=2)
def load_settings(*, require_signing: bool = False) -> Settings:
    db_path = Path(os.getenv("CAP_DATABASE_PATH", "data/control-plane.db")).resolve()
    database_url = os.getenv("CAP_DATABASE_URL", f"sqlite:///{db_path}")
    data_root = Path(os.getenv("CAP_DATA_ROOT", str(db_path.parent / "domains"))).resolve()
    admin_key = os.getenv("CAP_ADMIN_KEY")
    if not admin_key or admin_key in {"cap-local-admin", "change-me"}:
        raise ConfigurationError("CAP_ADMIN_KEY must be explicitly set to a non-default value")
    approval = os.getenv("CAP_PRODUCTION_APPROVAL_TOKEN")
    if not approval:
        raise ConfigurationError("CAP_PRODUCTION_APPROVAL_TOKEN is required")

    configured = os.getenv("CAP_SECRET_KEY")
    if configured:
        raw = configured.encode("ascii")
        try:
            Fernet(raw)
        except Exception as exc:  # fail closed
            raise ConfigurationError("CAP_SECRET_KEY must be a valid Fernet key") from exc
        secret_key = raw
    else:
        passphrase = os.getenv("CAP_SECRET_PASSPHRASE")
        salt_b64 = os.getenv("CAP_SECRET_SALT_B64")
        if not passphrase or not salt_b64:
            raise ConfigurationError(
                "set CAP_SECRET_KEY, or set both CAP_SECRET_PASSPHRASE and CAP_SECRET_SALT_B64"
            )
        try:
            salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        except Exception as exc:
            raise ConfigurationError("CAP_SECRET_SALT_B64 is invalid") from exc
        if len(salt) < 16:
            raise ConfigurationError("CAP_SECRET_SALT_B64 must decode to at least 16 bytes")
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=600_000)
        secret_key = base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))

    private_key = os.getenv("CAP_BUNDLE_PRIVATE_KEY_B64")
    public_key = os.getenv("CAP_BUNDLE_PUBLIC_KEY_B64")
    if require_signing and (not private_key or not public_key):
        raise ConfigurationError("bundle signing keys are required")

    allowlist = tuple(x.strip().lower() for x in os.getenv("CAP_HTTP_ALLOWLIST", "").split(",") if x.strip())
    return Settings(
        database_url=database_url,
        data_root=data_root,
        bootstrap_admin_key=admin_key,
        production_approval_token=approval,
        secret_key=secret_key,
        bundle_private_key_b64=private_key,
        bundle_public_key_b64=public_key,
        http_allowlist=allowlist,
        allow_private_http=_bool("CAP_ALLOW_PRIVATE_HTTP", False),
        max_http_response_bytes=int(os.getenv("CAP_MAX_HTTP_RESPONSE_BYTES", "1048576")),
        http_timeout_seconds=float(os.getenv("CAP_HTTP_TIMEOUT_SECONDS", "10")),
    )
