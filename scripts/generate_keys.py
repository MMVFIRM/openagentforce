from __future__ import annotations
import base64, os, secrets
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

private = Ed25519PrivateKey.generate()
public = private.public_key()
print(f"CAP_ADMIN_KEY={secrets.token_urlsafe(36)}")
print(f"CAP_PRODUCTION_APPROVAL_TOKEN={secrets.token_urlsafe(36)}")
print(f"CAP_SECRET_KEY={Fernet.generate_key().decode()}")
print(f"CAP_BUNDLE_PRIVATE_KEY_B64={base64.b64encode(private.private_bytes_raw()).decode()}")
print(f"CAP_BUNDLE_PUBLIC_KEY_B64={base64.b64encode(public.public_bytes_raw()).decode()}")
print("CAP_HTTP_ALLOWLIST=api.example.com")
