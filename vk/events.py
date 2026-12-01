"""Validated internal representations of supported VK events."""

import json
from dataclasses import dataclass
from typing import Any

from .exceptions import ValidationError


@dataclass(frozen=True, slots=True)
class IncomingVKMessage:
    transport_event_id: str
    callback_event_id: str | None
    user_id: int
    peer_id: int
    text: str
    conversation_message_id: int | None
    timestamp: int | None
    raw_type: str
    payload: dict[str, Any] | None = None
    sender_id: int | None = None
    outgoing: bool = False


def parse_event(raw: object) -> IncomingVKMessage | None:
    if not isinstance(raw, dict):
        raise ValidationError("VK event должен быть объектом")
    event_type = raw.get("type")
    if not isinstance(event_type, str):
        raise ValidationError("Некорректный тип VK event")
    if event_type not in {"message_new", "message_event"}:
        return None
    transport_event_id = raw.get("event_id")
    obj = raw.get("object")
    if not isinstance(transport_event_id, str) or not transport_event_id.strip() or not isinstance(obj, dict):
        raise ValidationError("Отсутствует event_id или object")
    message = obj.get("message", obj) if event_type == "message_new" else obj
    if not isinstance(message, dict):
        raise ValidationError("Некорректный message")
    sender_id = message.get("from_id")
    outgoing = event_type == "message_new" and message.get("out") == 1
    user_id = message.get("user_id") if event_type == "message_event" else (message.get("peer_id") if outgoing else sender_id)
    peer_id = message.get("peer_id")
    text = message.get("text", "")
    if type(user_id) is not int or user_id <= 0 or type(peer_id) is not int or peer_id <= 0 or not isinstance(text, str):
        raise ValidationError("Некорректные поля VK message")
    if event_type == "message_new" and type(sender_id) is not int:
        raise ValidationError("Некорректный отправитель VK message")
    cmid = message.get("conversation_message_id")
    timestamp = message.get("date")
    if cmid is not None and type(cmid) is not int:
        raise ValidationError("Некорректный conversation_message_id")
    if timestamp is not None and type(timestamp) is not int:
        raise ValidationError("Некорректный timestamp")
    payload = message.get("payload")
    if event_type == "message_new" and isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            raise ValidationError("Некорректный payload сообщения") from exc
    if payload is not None and not isinstance(payload, dict):
        raise ValidationError("Некорректный callback payload")
    callback_event_id = message.get("event_id") if event_type == "message_event" else None
    if event_type == "message_event" and (not isinstance(callback_event_id, str) or not callback_event_id.strip()):
        raise ValidationError("Отсутствует callback event_id")
    return IncomingVKMessage(transport_event_id.strip(), callback_event_id.strip() if callback_event_id else None, user_id, peer_id, text, cmid, timestamp, event_type, payload, sender_id, outgoing)
