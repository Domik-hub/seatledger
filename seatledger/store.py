"""Seat allocation and payment settlement on SQLite or PostgreSQL."""

import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from threading import BoundedSemaphore
from uuid import uuid4


HOLD_SECONDS = 600


class DomainError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        price_cents INTEGER NOT NULL CHECK (price_cents > 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS seats (
        event_id TEXT NOT NULL REFERENCES events(id),
        number INTEGER NOT NULL CHECK (number > 0),
        PRIMARY KEY (event_id, number)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reservations (
        id TEXT PRIMARY KEY,
        event_id TEXT NOT NULL,
        seat_number INTEGER NOT NULL,
        expires_at BIGINT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('held', 'expired', 'paid')),
        ticket_id TEXT UNIQUE,
        FOREIGN KEY (event_id, seat_number) REFERENCES seats(event_id, number),
        CHECK ((status = 'paid') = (ticket_id IS NOT NULL))
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS one_active_reservation_per_seat
    ON reservations(event_id, seat_number) WHERE status IN ('held', 'paid')
    """,
    """
    CREATE TABLE IF NOT EXISTS payments (
        payment_id TEXT PRIMARY KEY,
        reservation_id TEXT NOT NULL REFERENCES reservations(id),
        amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
        status TEXT NOT NULL CHECK (status IN ('captured', 'refund_required'))
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS one_capture_per_reservation
    ON payments(reservation_id) WHERE status = 'captured'
    """,
)


class Store:
    def __init__(self, database: str | None = None, clock: Callable = time.time):
        self.database = os.fspath(database or os.environ.get("DATABASE_URL") or "seatledger.db")
        if self.database == ":memory:":
            raise ValueError("Use a file path for SQLite so connections share the same data.")
        self.postgres = self.database.startswith(("postgresql://", "postgres://"))
        self.clock = clock
        # Each request owns one short transaction. Leave capacity for other DB clients.
        self._connections = BoundedSemaphore(16)

    @contextmanager
    def _transaction(self, *, write: bool = False):
        with self._connections:
            if self.postgres:
                import psycopg
                from psycopg.rows import dict_row

                connection = psycopg.connect(self.database, row_factory=dict_row)
            else:
                connection = sqlite3.connect(self.database, timeout=30, isolation_level=None)
                connection.row_factory = sqlite3.Row
            try:
                cursor = connection.cursor()
                if not self.postgres:
                    cursor.execute("PRAGMA foreign_keys = ON")
                    cursor.execute("BEGIN IMMEDIATE" if write else "BEGIN")

                def query(sql, params=()):
                    cursor.execute(sql.replace("?", "%s") if self.postgres else sql, params)
                    return cursor

                yield query
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()

    def initialize(self):
        with self._transaction(write=True) as query:
            if self.postgres:
                # Two server processes may both initialize an empty database at startup.
                query("SELECT pg_advisory_xact_lock(1852217201)")
            for statement in SCHEMA:
                query(statement)

    def create_event(self, name: str, seat_count: int, price_cents: int) -> dict:
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
            raise DomainError(422, "invalid_name", "Use an event name of 1 to 120 characters.")
        if type(seat_count) is not int or not 1 <= seat_count <= 1000:
            raise DomainError(422, "invalid_seat_count", "Seat count must be between 1 and 1000.")
        if type(price_cents) is not int or not 1 <= price_cents <= 10_000_000:
            raise DomainError(422, "invalid_price", "Price must be 1 to 10000000 cents.")

        event_id = str(uuid4())
        with self._transaction(write=True) as query:
            query("INSERT INTO events (id, name, price_cents) VALUES (?, ?, ?)",
                  (event_id, name.strip(), price_cents))
            query("""
                WITH RECURSIVE numbers(n) AS (
                    SELECT 1 UNION ALL SELECT n + 1 FROM numbers WHERE n < ?
                )
                INSERT INTO seats (event_id, number) SELECT ?, n FROM numbers
            """, (seat_count, event_id))
            return self._event(query, event_id)

    def _event(self, query, event_id: str) -> dict:
        event = query("SELECT id, name, price_cents FROM events WHERE id = ?", (event_id,)).fetchone()
        if event is None:
            raise DomainError(404, "event_not_found", "Event does not exist.")
        seats = query("""
            SELECT s.number, CASE
                WHEN r.status = 'paid' THEN 'sold'
                WHEN r.status = 'held' AND r.expires_at > ? THEN 'held'
                ELSE 'available'
            END AS status
            FROM seats s LEFT JOIN reservations r
                ON r.event_id = s.event_id AND r.seat_number = s.number
                AND r.status IN ('held', 'paid')
            WHERE s.event_id = ? ORDER BY s.number
        """, (int(self.clock()), event_id)).fetchall()
        return {**dict(event), "seats": [dict(seat) for seat in seats]}

    def get_event(self, event_id: str) -> dict:
        with self._transaction() as query:
            return self._event(query, event_id)

    def _lock_seat(self, query, event_id: str, seat_number: int):
        # All operations that change ownership lock the same permanent seat row.
        sql = "SELECT number FROM seats WHERE event_id = ? AND number = ?"
        if self.postgres:
            sql += " FOR UPDATE"
        if query(sql, (event_id, seat_number)).fetchone() is None:
            if query("SELECT id FROM events WHERE id = ?", (event_id,)).fetchone() is None:
                raise DomainError(404, "event_not_found", "Event does not exist.")
            raise DomainError(404, "seat_not_found", "Seat does not exist in this event.")

    def reserve(self, event_id: str, seat_number: int) -> dict:
        if type(seat_number) is not int or not 1 <= seat_number <= 1000:
            raise DomainError(422, "invalid_seat_number", "Seat number must be between 1 and 1000.")
        with self._transaction(write=True) as query:
            self._lock_seat(query, event_id, seat_number)
            now = int(self.clock())
            query("""
                UPDATE reservations SET status = 'expired'
                WHERE event_id = ? AND seat_number = ? AND status = 'held' AND expires_at <= ?
            """, (event_id, seat_number, now))
            reservation_id = str(uuid4())
            inserted = query("""
                INSERT INTO reservations (id, event_id, seat_number, expires_at, status)
                VALUES (?, ?, ?, ?, 'held')
                ON CONFLICT (event_id, seat_number) WHERE status IN ('held', 'paid') DO NOTHING
            """, (reservation_id, event_id, seat_number, now + HOLD_SECONDS)).rowcount
            if not inserted:
                raise DomainError(409, "seat_unavailable", "The seat is already reserved or sold.")
            return self._reservation(query, reservation_id, now)

    def _reservation(self, query, reservation_id: str, now: int) -> dict:
        row = query("""
            SELECT id, event_id, seat_number, status, expires_at, ticket_id
            FROM reservations WHERE id = ?
        """, (reservation_id,)).fetchone()
        if row is None:
            raise DomainError(404, "reservation_not_found", "Reservation does not exist.")
        reservation = dict(row)
        if reservation["status"] == "held" and reservation["expires_at"] <= now:
            reservation["status"] = "expired"
        return reservation

    def get_reservation(self, reservation_id: str) -> dict:
        with self._transaction() as query:
            return self._reservation(query, reservation_id, int(self.clock()))

    def pay(self, reservation_id: str, payment_id: str) -> dict:
        if not isinstance(payment_id, str) or not 1 <= len(payment_id.strip()) <= 128:
            raise DomainError(422, "invalid_payment_id", "Use a payment ID of 1 to 128 characters.")
        with self._transaction(write=True) as query:
            seat = query("""
                SELECT r.event_id, r.seat_number, e.price_cents
                FROM reservations r JOIN events e ON e.id = r.event_id WHERE r.id = ?
            """, (reservation_id,)).fetchone()
            if seat is None:
                raise DomainError(404, "reservation_not_found", "Reservation does not exist.")
            self._lock_seat(query, seat["event_id"], seat["seat_number"])
            reservation = self._reservation(query, reservation_id, int(self.clock()))
            status = "captured" if reservation["status"] == "held" else "refund_required"
            inserted = query("""
                INSERT INTO payments (payment_id, reservation_id, amount_cents, status)
                VALUES (?, ?, ?, ?) ON CONFLICT (payment_id) DO NOTHING
            """, (payment_id, reservation_id, seat["price_cents"], status)).rowcount

            if not inserted:
                previous = query("""
                    SELECT reservation_id, status FROM payments WHERE payment_id = ?
                """, (payment_id,)).fetchone()
                if previous["reservation_id"] != reservation_id:
                    raise DomainError(409, "payment_id_conflict",
                                      "This payment ID belongs to another reservation.")
                status = previous["status"]
            elif status == "captured":
                reservation["ticket_id"] = str(uuid4())
                query("UPDATE reservations SET status = 'paid', ticket_id = ? WHERE id = ?",
                      (reservation["ticket_id"], reservation_id))
            elif reservation["status"] == "expired":
                query("UPDATE reservations SET status = 'expired' WHERE id = ? AND status = 'held'",
                      (reservation_id,))

            return {
                "payment_id": payment_id,
                "reservation_id": reservation_id,
                "status": status,
                "ticket_id": reservation["ticket_id"] if status == "captured" else None,
            }
