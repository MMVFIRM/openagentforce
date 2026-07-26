from __future__ import annotations

import json
import time
from dataclasses import dataclass
from threading import RLock
from typing import Any, Mapping

from .client import SalesforceClient


class SchemaValidationError(ValueError):
    pass


@dataclass(frozen=True)
class FieldInfo:
    name: str
    type: str
    label: str
    nillable: bool
    createable: bool
    updateable: bool
    calculated: bool
    length: int | None
    precision: int | None
    scale: int | None
    reference_to: tuple[str, ...]
    relationship_name: str | None
    external_id: bool
    unique: bool
    picklist_values: tuple[str, ...]


@dataclass(frozen=True)
class ObjectInfo:
    name: str
    label: str
    key_prefix: str | None
    queryable: bool
    createable: bool
    updateable: bool
    deletable: bool
    custom: bool
    fields: dict[str, FieldInfo]
    child_relationships: tuple[dict[str, Any], ...]


class SalesforceSchemaCatalog:
    """Org-aware metadata catalog that enforces Salesforce object and field capabilities."""

    def __init__(self, client: SalesforceClient, *, ttl_seconds: float = 900.0):
        self.client = client
        self.ttl_seconds = ttl_seconds
        self._global: tuple[float, dict[str, Any]] | None = None
        self._objects: dict[str, tuple[float, ObjectInfo]] = {}
        self._lock = RLock()

    @staticmethod
    def _field(raw: Mapping[str, Any]) -> FieldInfo:
        picklist = tuple(str(x.get("value")) for x in raw.get("picklistValues", []) if x.get("active", True))
        return FieldInfo(
            name=str(raw["name"]), type=str(raw.get("type", "string")), label=str(raw.get("label", raw["name"])),
            nillable=bool(raw.get("nillable", True)), createable=bool(raw.get("createable", False)),
            updateable=bool(raw.get("updateable", False)), calculated=bool(raw.get("calculated", False)),
            length=int(raw["length"]) if raw.get("length") is not None else None,
            precision=int(raw["precision"]) if raw.get("precision") is not None else None,
            scale=int(raw["scale"]) if raw.get("scale") is not None else None,
            reference_to=tuple(raw.get("referenceTo") or ()), relationship_name=raw.get("relationshipName"),
            external_id=bool(raw.get("externalId", False)), unique=bool(raw.get("unique", False)),
            picklist_values=picklist,
        )

    def global_describe(self, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            if not force and self._global and now - self._global[0] < self.ttl_seconds:
                return self._global[1]
            value = self.client.describe_global()
            self._global = (now, value)
            return value

    def object(self, name: str, *, force: bool = False) -> ObjectInfo:
        with self._lock:
            now = time.time()
            cached = self._objects.get(name)
            if not force and cached and now - cached[0] < self.ttl_seconds:
                return cached[1]
            raw = self.client.describe(name)
            info = ObjectInfo(
                name=str(raw["name"]), label=str(raw.get("label", raw["name"])), key_prefix=raw.get("keyPrefix"),
                queryable=bool(raw.get("queryable", False)), createable=bool(raw.get("createable", False)),
                updateable=bool(raw.get("updateable", False)), deletable=bool(raw.get("deletable", False)),
                custom=bool(raw.get("custom", False)),
                fields={f["name"]: self._field(f) for f in raw.get("fields", [])},
                child_relationships=tuple(raw.get("childRelationships") or ()),
            )
            self._objects[name] = (now, info)
            return info

    @staticmethod
    def _validate_value(field: FieldInfo, value: Any) -> None:
        if value is None:
            if not field.nillable:
                raise SchemaValidationError(f"{field.name} is not nillable")
            return
        if field.picklist_values and str(value) not in field.picklist_values:
            raise SchemaValidationError(f"{field.name} must be one of {list(field.picklist_values)}")
        if field.type in {"boolean"} and not isinstance(value, bool):
            raise SchemaValidationError(f"{field.name} must be boolean")
        if field.type in {"int"} and (not isinstance(value, int) or isinstance(value, bool)):
            raise SchemaValidationError(f"{field.name} must be integer")
        if field.type in {"double", "currency", "percent"} and not isinstance(value, (int, float)):
            raise SchemaValidationError(f"{field.name} must be numeric")
        if field.type in {"string", "textarea", "phone", "url", "email", "encryptedstring", "id", "reference"}:
            if not isinstance(value, str):
                raise SchemaValidationError(f"{field.name} must be string")
            if field.length and len(value) > field.length:
                raise SchemaValidationError(f"{field.name} exceeds maximum length {field.length}")

    def validate_record(self, object_name: str, values: Mapping[str, Any], *, operation: str) -> dict[str, Any]:
        info = self.object(object_name)
        if operation == "create" and not info.createable:
            raise SchemaValidationError(f"{object_name} is not createable")
        if operation in {"update", "upsert"} and not info.updateable:
            raise SchemaValidationError(f"{object_name} is not updateable")
        clean: dict[str, Any] = {}
        for name, value in values.items():
            field = info.fields.get(name)
            if field is None:
                raise SchemaValidationError(f"unknown field {object_name}.{name}")
            allowed = field.createable if operation == "create" else field.updateable
            if not allowed or field.calculated:
                raise SchemaValidationError(f"field {object_name}.{name} is not writable for {operation}")
            self._validate_value(field, value)
            clean[name] = value
        if operation == "create":
            missing = [f.name for f in info.fields.values() if f.createable and not f.nillable and not f.calculated and f.name not in clean and f.name not in {"Id", "OwnerId", "CreatedDate", "LastModifiedDate"}]
            if missing:
                raise SchemaValidationError(f"missing required fields for {object_name}: {missing}")
        return clean

    def object_from_record_id(self, record_id: str, *, candidates: tuple[str, ...] = ()) -> str | None:
        prefix=str(record_id)[:3]
        rows=self.global_describe().get("sobjects",[])
        matches=[str(row.get("name")) for row in rows if row.get("keyPrefix")==prefix]
        if candidates:
            matches=[name for name in matches if name in candidates]
        return matches[0] if len(matches)==1 else None

    def external_id_fields(self, object_name: str) -> list[str]:
        return [f.name for f in self.object(object_name).fields.values() if f.external_id]

    def relationship_fields(self, object_name: str) -> list[FieldInfo]:
        return [f for f in self.object(object_name).fields.values() if f.reference_to]

    def json_schema(self, object_name: str, *, operation: str = "create") -> dict[str, Any]:
        info = self.object(object_name)
        props: dict[str, Any] = {}
        required: list[str] = []
        type_map = {
            "boolean": "boolean", "int": "integer", "double": "number", "currency": "number", "percent": "number",
            "date": "string", "datetime": "string", "time": "string",
        }
        for f in info.fields.values():
            writable = f.createable if operation == "create" else f.updateable
            if not writable or f.calculated:
                continue
            schema: dict[str, Any] = {"type": type_map.get(f.type, "string"), "title": f.label, "x-salesforce-type": f.type}
            if f.length: schema["maxLength"] = f.length
            if f.picklist_values: schema["enum"] = list(f.picklist_values)
            if f.reference_to: schema["x-reference-to"] = list(f.reference_to)
            props[f.name] = schema
            if operation == "create" and not f.nillable:
                required.append(f.name)
        return {"type": "object", "properties": props, "required": required, "additionalProperties": False}
