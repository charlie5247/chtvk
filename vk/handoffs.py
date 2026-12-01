"""Route operator handoffs and retry durable VK notifications."""

import logging
from contextlib import closing
from pathlib import Path
from sqlite3 import Error
from threading import Event

from bot_logic import BOT_TEXT
from handoff_repository import HandoffRepository

from .exceptions import PermanentVKError, TemporaryVKError
from .keyboards import handoff_keyboard, operator_keyboard

logger = logging.getLogger(__name__)
VK_ERRORS = (PermanentVKError, TemporaryVKError, TimeoutError)


def read_operator_ids(path: str) -> set[int] | None:
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
        values = {line.partition("#")[0].strip() for line in lines} - {""}
        if any(not value.isascii() or not value.isdecimal() or len(value) > 10 for value in values):
            raise ValueError
        ids = {int(value) for value in values}
        if any(not 0 < user_id < 2_000_000_000 for user_id in ids):
            raise ValueError
        return ids
    except (OSError, ValueError):
        logger.warning("Operator list is missing, unreadable or invalid")
        return None


class HandoffNotifier:
    def __init__(self, connection_factory, client, operators_path: str):
        self.connection_factory = connection_factory
        self.client = client
        self.operators_path = operators_path
        self.ready = Event()

    def run(self, stopping: Event, interval: float = 120) -> None:
        while not stopping.is_set():
            self.ready.clear()
            try:
                self.flush()
            except Error:
                logger.exception("Could not process operator handoffs in SQLite")
            self.ready.wait(interval)

    def flush(self) -> None:
        with closing(self.connection_factory()) as connection:
            handoffs = HandoffRepository(connection)
            for confirmation in handoffs.confirmations():
                user_id, random_id = confirmation
                try:
                    self.client.send_queued_message(user_id, BOT_TEXT, operator_keyboard(), random_id)
                except VK_ERRORS:
                    logger.warning("Could not send return confirmation for user %s", user_id)
                    continue
                handoffs.mark_confirmed(user_id, random_id)

            operator_ids = read_operator_ids(self.operators_path)
            if operator_ids is None:
                return
            # An empty file may be the intermediate state of a save in a text editor.
            if operator_ids:
                handoffs.release_removed_operators(operator_ids)
            pending = handoffs.pending()
            if not pending or not operator_ids:
                return
            try:
                online = self.client.online_operators(operator_ids)
            except VK_ERRORS:
                logger.warning("Could not check which operators are online")
                return

            for user_id, ticket in pending:
                for operator_id in sorted((online & operator_ids) - {user_id}):
                    random_id = handoffs.prepare_delivery(ticket, operator_id)
                    if random_id is None:
                        continue
                    text = f"Пользователь запросил оператора.\nVK ID: {user_id}\nПрофиль: https://vk.com/id{user_id}"
                    try:
                        self.client.send_queued_message(operator_id, text, handoff_keyboard(ticket), random_id)
                    except VK_ERRORS:
                        logger.warning("Could not notify operator %s about a handoff", operator_id)
                        continue
                    handoffs.mark_delivered(ticket, operator_id)
