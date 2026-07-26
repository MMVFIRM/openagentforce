from __future__ import annotations

import datetime as dt
import decimal
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_ALLOWED_OPS = {"=", "!=", "<", "<=", ">", ">=", "LIKE", "IN", "NOT IN", "INCLUDES", "EXCLUDES"}


class SoqlError(ValueError):
    pass


def identifier(value: str) -> str:
    if not _IDENTIFIER.fullmatch(value):
        raise SoqlError(f"invalid SOQL identifier: {value!r}")
    return value


def literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float, decimal.Decimal)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        if not items:
            raise SoqlError("SOQL IN lists cannot be empty")
        return "(" + ", ".join(literal(x) for x in items) + ")"
    text = str(value).replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r")
    return f"'{text}'"


@dataclass(frozen=True)
class Condition:
    field: str
    op: str
    value: Any

    def render(self) -> str:
        op = self.op.upper().strip()
        if op not in _ALLOWED_OPS:
            raise SoqlError(f"unsupported SOQL operator: {op}")
        return f"{identifier(self.field)} {op} {literal(self.value)}"


@dataclass
class SelectQuery:
    object_name: str
    fields: list[str]
    conditions: list[Condition] = field(default_factory=list)
    order_by: list[tuple[str, str]] = field(default_factory=list)
    limit: int | None = None
    offset: int | None = None
    for_update: bool = False

    def render(self) -> str:
        if not self.fields:
            raise SoqlError("at least one field is required")
        out = f"SELECT {', '.join(identifier(x) for x in self.fields)} FROM {identifier(self.object_name)}"
        if self.conditions:
            out += " WHERE " + " AND ".join(x.render() for x in self.conditions)
        if self.order_by:
            pieces = []
            for field_name, direction in self.order_by:
                direction = direction.upper()
                if direction not in {"ASC", "DESC"}:
                    raise SoqlError("order direction must be ASC or DESC")
                pieces.append(f"{identifier(field_name)} {direction}")
            out += " ORDER BY " + ", ".join(pieces)
        if self.limit is not None:
            if not 1 <= self.limit <= 50000:
                raise SoqlError("limit must be between 1 and 50000")
            out += f" LIMIT {self.limit}"
        if self.offset is not None:
            if not 0 <= self.offset <= 2000:
                raise SoqlError("offset must be between 0 and 2000")
            out += f" OFFSET {self.offset}"
        if self.for_update:
            out += " FOR UPDATE"
        return out
