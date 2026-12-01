"""Persistent handoffs and their delivery state."""

import secrets
import sqlite3


def message_random_id() -> int:
    return secrets.randbelow(2**31 - 1) + 1


class HandoffRepository:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def open(self, user_id: int) -> bool:
        self.connection.execute("DELETE FROM handoff_confirmations WHERE user_id = ?", (user_id,))
        created = self.connection.execute(
            "INSERT INTO operator_handoffs(user_id, ticket) VALUES (?, ?) ON CONFLICT(user_id) DO NOTHING",
            (user_id, secrets.token_urlsafe(18)),
        )
        return created.rowcount == 1

    def close(self, user_id: int) -> None:
        self.connection.execute("DELETE FROM operator_handoffs WHERE user_id = ?", (user_id,))

    def pending(self) -> list:
        return self.connection.execute(
            "SELECT user_id, ticket FROM operator_handoffs WHERE assigned_to IS NULL ORDER BY rowid"
        ).fetchall()

    def prepare_delivery(self, ticket: str, operator_id: int) -> int | None:
        with self.connection:
            self.connection.execute(
                """INSERT INTO handoff_deliveries(ticket, operator_id, random_id)
                   SELECT ticket, ?, ? FROM operator_handoffs WHERE ticket = ? AND assigned_to IS NULL
                   ON CONFLICT(ticket, operator_id) DO NOTHING""",
                (operator_id, message_random_id(), ticket),
            )
            row = self.connection.execute(
                """SELECT d.random_id FROM handoff_deliveries AS d
                   JOIN operator_handoffs AS h ON h.ticket = d.ticket
                   WHERE d.ticket = ? AND d.operator_id = ? AND d.delivered = 0 AND h.assigned_to IS NULL""",
                (ticket, operator_id),
            ).fetchone()
        return row["random_id"] if row else None

    def mark_delivered(self, ticket: str, operator_id: int) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE handoff_deliveries SET delivered = 1 WHERE ticket = ? AND operator_id = ?",
                (ticket, operator_id),
            )

    def for_operator(self, ticket: str, operator_id: int):
        return self.connection.execute(
            """SELECT h.user_id, h.assigned_to FROM operator_handoffs AS h
               JOIN handoff_deliveries AS d ON d.ticket = h.ticket
               WHERE h.ticket = ? AND d.operator_id = ?""",
            (ticket, operator_id),
        ).fetchone()

    def assign(self, ticket: str, operator_id: int) -> None:
        self.connection.execute(
            "UPDATE operator_handoffs SET assigned_to = ? WHERE ticket = ?", (operator_id, ticket)
        )

    def release_removed_operators(self, allowed: set[int]) -> None:
        assigned = self.connection.execute(
            "SELECT DISTINCT assigned_to FROM operator_handoffs WHERE assigned_to IS NOT NULL"
        )
        removed = {row["assigned_to"] for row in assigned} - allowed
        with self.connection:
            self.connection.executemany(
                "UPDATE operator_handoffs SET assigned_to = NULL WHERE assigned_to = ?",
                [(operator_id,) for operator_id in removed],
            )

    def confirm_return(self, user_id: int) -> None:
        self.connection.execute(
            "INSERT INTO handoff_confirmations(user_id, random_id) VALUES (?, ?)",
            (user_id, message_random_id()),
        )

    def confirmations(self) -> list:
        return self.connection.execute("SELECT user_id, random_id FROM handoff_confirmations").fetchall()

    def mark_confirmed(self, user_id: int, random_id: int) -> None:
        with self.connection:
            self.connection.execute(
                "DELETE FROM handoff_confirmations WHERE user_id = ? AND random_id = ?",
                (user_id, random_id),
            )
