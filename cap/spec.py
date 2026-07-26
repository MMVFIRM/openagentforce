from __future__ import annotations

import hashlib
import json
from typing import Any


class SpecError(ValueError):
    pass


def checksum_spec(spec: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_spec(spec: dict[str, Any]) -> None:
    if not isinstance(spec, dict): raise SpecError("agent spec must be an object")
    for key in ("name", "engine", "actions", "policies"):
        if key not in spec: raise SpecError(f"missing required field {key}")
    if spec["engine"] not in {"deterministic", "script", "cognitive"}: raise SpecError("unsupported engine")
    action_names = set()
    for action in spec.get("actions", []):
        for key in ("name", "connector", "operation", "input_schema"):
            if key not in action: raise SpecError(f"action missing {key}")
        if action["name"] in action_names: raise SpecError("duplicate action name")
        action_names.add(action["name"])
    policies = {x.get("name") for x in spec.get("policies", [])}
    for action in spec.get("actions", []):
        missing = set(action.get("policies", [])) - policies
        if missing: raise SpecError(f"action {action['name']} references missing policies {sorted(missing)}")
