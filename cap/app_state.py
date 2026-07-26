from __future__ import annotations

_SERVICE=None

def set_engine_service(service):
    global _SERVICE; _SERVICE=service

def get_engine_service():
    if _SERVICE is None: raise RuntimeError("platform engine service has not been initialized")
    return _SERVICE
