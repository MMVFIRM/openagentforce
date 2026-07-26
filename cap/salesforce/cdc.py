from __future__ import annotations

import base64
import datetime as dt
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class SalesforceChangeEvent:
    object_name: str
    record_ids: tuple[str, ...]
    change_type: str
    commit_number: int | None
    transaction_key: str | None
    sequence_number: int | None
    commit_timestamp: dt.datetime | None
    changed_fields: tuple[str, ...]
    nulled_fields: tuple[str, ...]
    diff_fields: tuple[str, ...]
    payload: dict[str, Any]
    replay_id_b64: str | None


def _set_bit_positions(bitmap: str | bytes) -> tuple[int, ...]:
    """Return the set-bit positions used by Salesforce CDC bitmaps.

    Salesforce emits hexadecimal strings such as ``0x650004E0``. The numeric
    least-significant bit is field position zero. This is equivalent to the
    byte reversal plus little-endian BitSet conversion used in Salesforce's
    reference Java implementation.
    """
    if isinstance(bitmap, bytes):
        value = int.from_bytes(bitmap, byteorder="big", signed=False)
    else:
        text = str(bitmap).strip()
        if text.lower().startswith("0x"):
            text = text[2:]
        if not text:
            return ()
        try:
            value = int(text, 16)
        except ValueError:
            return ()
    positions: list[int] = []
    position = 0
    while value:
        if value & 1:
            positions.append(position)
        value >>= 1
        position += 1
    return tuple(positions)


def _unwrap_avro_type(value: Any) -> Any:
    """Select the non-null/non-string record branch from an Avro union."""
    if isinstance(value, list):
        candidates = [item for item in value if not (isinstance(item, str) and item in {"null", "string"})]
        for item in candidates:
            if isinstance(item, Mapping) and item.get("type") == "record":
                return item
        return candidates[-1] if candidates else None
    if isinstance(value, Mapping) and isinstance(value.get("type"), list):
        return _unwrap_avro_type(value["type"])
    return value


def _field_name(field: Any) -> str:
    return str(field.get("name")) if isinstance(field, Mapping) else str(field)


def _nested_fields(field: Any) -> list[Any]:
    if not isinstance(field, Mapping):
        return []
    schema = _unwrap_avro_type(field.get("type"))
    if isinstance(schema, Mapping) and schema.get("type") == "record":
        return list(schema.get("fields") or [])
    return []


def _decode_bitmap(bitmap: Any, schema_fields: Sequence[Any]) -> tuple[str, ...]:
    """Expand Salesforce CDC top-level and compound-field bitmaps.

    Supported wire forms include a top-level bitmap (for example ``0x04``)
    followed by compound entries (for example ``4-0x10``), where ``4`` is the
    parent field's position in the complete Avro record schema. If every child
    of a compound field changed, Salesforce's reference behavior collapses the
    result to the parent field name; otherwise dotted child names are returned.

    ``schema_fields`` can be a simple list of names for unit tests/flat schemas,
    or the complete Avro ``fields`` array returned by Pub/Sub ``GetSchema``.
    """
    if bitmap is None:
        return ()
    parts = list(bitmap) if isinstance(bitmap, (list, tuple)) else [bitmap]
    if not parts:
        return ()

    selected: list[str] = []

    def add(name: str) -> None:
        if name and name not in selected:
            selected.append(name)

    for part in parts:
        if isinstance(part, bytes):
            for index in _set_bit_positions(part):
                if index < len(schema_fields):
                    add(_field_name(schema_fields[index]))
            continue

        text = str(part).strip()
        if not text:
            continue
        if "-" in text:
            parent_text, child_bitmap = text.split("-", 1)
            try:
                parent_index = int(parent_text)
            except ValueError:
                add(text)
                continue
            if not 0 <= parent_index < len(schema_fields):
                continue
            parent = schema_fields[parent_index]
            parent_name = _field_name(parent)
            children = _nested_fields(parent)
            if not children:
                continue
            child_positions = [i for i in _set_bit_positions(child_bitmap) if i < len(children)]
            if child_positions and len(set(child_positions)) == len(children):
                add(parent_name)
            else:
                for index in child_positions:
                    add(f"{parent_name}.{_field_name(children[index])}")
            continue
        if text.lower().startswith("0x") or all(ch in "0123456789abcdefABCDEF" for ch in text):
            for index in _set_bit_positions(text):
                if index < len(schema_fields):
                    add(_field_name(schema_fields[index]))
            continue
        # Some clients or fixtures may already expand the bitmap to names.
        add(text)

    return tuple(selected)


def normalize_change_event(
    decoded: Mapping[str, Any],
    *,
    schema_fields: Sequence[Any],
    replay_id: bytes | None = None,
    topic: str | None = None,
) -> SalesforceChangeEvent:
    header = decoded.get("ChangeEventHeader") or decoded.get("changeEventHeader") or {}
    if not isinstance(header, Mapping):
        raise ValueError("CDC payload lacks ChangeEventHeader")
    object_name = str(header.get("entityName") or "")
    if not object_name and topic:
        leaf = topic.rsplit("/", 1)[-1]
        object_name = leaf.removesuffix("ChangeEvent").removesuffix("__ChangeEvent")
    timestamp = header.get("commitTimestamp")
    commit_dt = None
    if timestamp is not None:
        value = float(timestamp)
        if value > 10_000_000_000:
            value /= 1000.0
        commit_dt = dt.datetime.fromtimestamp(value, tz=dt.timezone.utc)

    # Pub/Sub CDC places these arrays in ChangeEventHeader. Supporting a
    # top-level fallback keeps compatibility with older fixtures and clients.
    changed_bitmap = header.get("changedFields", decoded.get("changedFields"))
    nulled_bitmap = header.get("nulledFields", decoded.get("nulledFields"))
    diff_bitmap = header.get("diffFields", decoded.get("diffFields"))
    payload = {
        k: v
        for k, v in decoded.items()
        if k not in {"ChangeEventHeader", "changeEventHeader", "changedFields", "nulledFields", "diffFields"}
    }
    return SalesforceChangeEvent(
        object_name=object_name,
        record_ids=tuple(str(x) for x in header.get("recordIds") or ()),
        change_type=str(header.get("changeType") or "UNKNOWN"),
        commit_number=int(header["commitNumber"]) if header.get("commitNumber") is not None else None,
        transaction_key=header.get("transactionKey"),
        sequence_number=int(header["sequenceNumber"]) if header.get("sequenceNumber") is not None else None,
        commit_timestamp=commit_dt,
        changed_fields=_decode_bitmap(changed_bitmap, schema_fields),
        nulled_fields=_decode_bitmap(nulled_bitmap, schema_fields),
        diff_fields=_decode_bitmap(diff_bitmap, schema_fields),
        payload=payload,
        replay_id_b64=base64.b64encode(replay_id).decode("ascii") if replay_id else None,
    )
