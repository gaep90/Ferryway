"""Protocol messages of the inventory as plain JSON-ready values, and their limits.

Every string an agent sends is untrusted: it is checked against :data:`MAX_STRING_BYTES`
(:func:`check`) and cleaned of control characters (:func:`plain`), which PostgreSQL refuses in
text and JSON. Enumerations become their lower-case name without the type prefix
(``MOUNT_TYPE_BIND`` -> ``bind``).
"""

from typing import Any

from google.protobuf.descriptor import EnumDescriptor, FieldDescriptor  # type: ignore[import-untyped]
from google.protobuf.message import Message  # type: ignore[import-untyped]

from ferryway_central.channel.protocol import clean_text

MAX_LIST = 5000
"""Most entries of any list (stacks, containers, mounts, volumes...) in one inventory."""
MAX_STRING_BYTES = 4096


class InventoryError(Exception):
    """An inventory (or a chunk of it) breaks a limit or a rule; the message is safe to log."""


def _map_value(field: FieldDescriptor) -> FieldDescriptor | None:
    """The value field of a ``map<K, V>`` field (a repeated message of a map entry type), or
    None for any other field."""
    if field.type != FieldDescriptor.TYPE_MESSAGE or not field.message_type.GetOptions().map_entry:
        return None
    value: FieldDescriptor = field.message_type.fields_by_name["value"]
    return value


def _check_value(field: FieldDescriptor, item: Any, name: str) -> None:
    if field.type == FieldDescriptor.TYPE_STRING:
        if len(item.encode("utf-8")) > MAX_STRING_BYTES:
            raise InventoryError(f"{name}: text longer than {MAX_STRING_BYTES} bytes")
    elif field.type == FieldDescriptor.TYPE_BYTES:
        if len(item) > MAX_STRING_BYTES:
            raise InventoryError(f"{name}: value longer than {MAX_STRING_BYTES} bytes")
    elif field.type == FieldDescriptor.TYPE_MESSAGE:
        check(item, name + ".")


def check(message: Message, path: str = "") -> None:
    """Raise :class:`InventoryError` when a list (or map) is longer than :data:`MAX_LIST` or a
    string longer than :data:`MAX_STRING_BYTES` anywhere in ``message``."""
    for field, value in message.ListFields():
        name = f"{path}{field.name}"
        map_value = _map_value(field)
        if map_value is not None:
            # A map (phase 2: ``IpamPool.aux_addresses``): iterating it gives its keys only.
            if len(value) > MAX_LIST:
                raise InventoryError(f"{name}: more than {MAX_LIST} entries")
            key_field = field.message_type.fields_by_name["key"]
            for key, item in value.items():
                _check_value(key_field, key, name)
                _check_value(map_value, item, name)
            continue
        items = list(value) if field.is_repeated else [value]
        if field.is_repeated and len(items) > MAX_LIST:
            raise InventoryError(f"{name}: more than {MAX_LIST} entries")
        for item in items:
            _check_value(field, item, name)


_PREFIXES: dict[str, str] = {}


def enum_name(enum: EnumDescriptor, number: int) -> str:
    """``MOUNT_TYPE_BIND`` -> ``bind``; unknown numbers -> ``unspecified``."""
    prefix = _PREFIXES.get(enum.full_name)
    if prefix is None:
        names = [v.name for v in enum.values]
        prefix = names[0]
        for name in names[1:]:
            while not name.startswith(prefix):
                prefix = prefix[:-1]
        prefix = prefix[: prefix.rfind("_") + 1] if "_" in prefix else ""
        _PREFIXES[enum.full_name] = prefix
    value = enum.values_by_number.get(number)
    if value is None:
        return "unspecified"
    label = str(value.name)
    return label[len(prefix) :].lower()


def _scalar(field: FieldDescriptor, value: Any) -> Any:
    if field.type == FieldDescriptor.TYPE_STRING:
        return clean_text(value, MAX_STRING_BYTES)
    if field.type == FieldDescriptor.TYPE_ENUM:
        return enum_name(field.enum_type, value)
    if field.type == FieldDescriptor.TYPE_MESSAGE:
        return plain(value)
    if field.type == FieldDescriptor.TYPE_BYTES:
        return None  # never copied (the reserved payload fields)
    return value


def plain(message: Message) -> dict[str, Any]:
    """Every field of ``message`` (defaults included; unset sub-messages as None)."""
    out: dict[str, Any] = {}
    for field in message.DESCRIPTOR.fields:
        if field.type == FieldDescriptor.TYPE_BYTES:
            continue
        value = getattr(message, field.name)
        map_value = _map_value(field)
        if map_value is not None:
            out[field.name] = {
                clean_text(str(k), MAX_STRING_BYTES): _scalar(map_value, v)
                for k, v in sorted(value.items())
            }
        elif field.is_repeated:
            out[field.name] = [_scalar(field, item) for item in value]
        elif field.type == FieldDescriptor.TYPE_MESSAGE:
            out[field.name] = plain(value) if message.HasField(field.name) else None
        else:
            out[field.name] = _scalar(field, value)
    return out
