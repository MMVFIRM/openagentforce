from __future__ import annotations

import base64
import sys
import os
import shutil
from pathlib import Path

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ROOT=Path('/tmp/cap-v04-tests')
shutil.rmtree(ROOT,ignore_errors=True); ROOT.mkdir(parents=True)
private=Ed25519PrivateKey.generate(); public=private.public_key()
os.environ.update({
    'CAP_ADMIN_KEY':'test-admin-'+('x'*40),
    'CAP_PRODUCTION_APPROVAL_TOKEN':'approval-'+('y'*40),
    'CAP_SECRET_KEY':Fernet.generate_key().decode(),
    'CAP_BUNDLE_PRIVATE_KEY_B64':base64.b64encode(private.private_bytes_raw()).decode(),
    'CAP_BUNDLE_PUBLIC_KEY_B64':base64.b64encode(public.public_bytes_raw()).decode(),
    'CAP_DATABASE_PATH':str(ROOT/'control.db'),
    'CAP_DATA_ROOT':str(ROOT/'domains'),
    'CAP_HTTP_ALLOWLIST':'localhost,127.0.0.1',
    'CAP_ALLOW_PRIVATE_HTTP':'true',
    'CAP_HTTP_TIMEOUT_SECONDS':'0.15',
})

import pytest
from fastapi.testclient import TestClient
from cap.app import app

@pytest.fixture(scope='session')
def client():
    with TestClient(app) as c: yield c

@pytest.fixture(scope='session')
def headers():
    return {'X-API-Key':os.environ['CAP_ADMIN_KEY']}
