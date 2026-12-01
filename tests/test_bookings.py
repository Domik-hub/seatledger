import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from uuid import uuid4

from seatledger.server import build_server
from seatledger.store import DomainError, Store


class Clock:
    def __init__(self):
        self.now = 1_800_000_000

    def __call__(self):
        return self.now


class BookingCases:
    def setUp(self):
        self.clock = Clock()
        self.store = Store(self.database, clock=self.clock)
        self.store.initialize()
        self.event = self.store.create_event(f"Live at {uuid4().hex}", 2, 2500)
        self.event_id = self.event["id"]

    def seat_status(self, number):
        seats = self.store.get_event(self.event_id)["seats"]
        return next(seat["status"] for seat in seats if seat["number"] == number)

    def test_one_of_one_hundred_contenders_can_hold_a_seat(self):
        workers = 100
        gate = threading.Barrier(workers, timeout=30)

        def compete(_):
            gate.wait()
            try:
                return self.store.reserve(self.event_id, 1)
            except DomainError as error:
                return error.status

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(compete, range(workers)))

        winners = [result for result in outcomes if isinstance(result, dict)]
        self.assertEqual(len(winners), 1)
        self.assertEqual(outcomes.count(409), 99)
        self.assertEqual(winners[0]["status"], "held")
        self.assertEqual(self.seat_status(1), "held")
        self.assertEqual(self.seat_status(2), "available")

    def test_concurrent_and_replayed_payment_returns_original_ticket(self):
        reservation = self.store.reserve(self.event_id, 1)
        payment_id = uuid4().hex
        gate = threading.Barrier(8, timeout=30)

        def deliver(_):
            gate.wait()
            return self.store.pay(reservation["id"], payment_id)

        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(deliver, range(8)))

        original = receipts[0]
        self.assertEqual(original["status"], "captured")
        self.assertTrue(original["ticket_id"])
        self.assertTrue(all(receipt == original for receipt in receipts))
        self.assertEqual(self.store.pay(reservation["id"], payment_id), original)
        persisted = self.store.get_reservation(reservation["id"])
        self.assertEqual(persisted["ticket_id"], original["ticket_id"])
        self.assertEqual(self.seat_status(1), "sold")

    def test_distinct_second_charge_requires_a_refund(self):
        reservation = self.store.reserve(self.event_id, 1)
        original = self.store.pay(reservation["id"], uuid4().hex)
        second_id = uuid4().hex
        second = self.store.pay(reservation["id"], second_id)

        self.assertEqual(second["status"], "refund_required")
        self.assertIsNone(second["ticket_id"])
        self.assertEqual(self.store.pay(reservation["id"], second_id), second)
        persisted = self.store.get_reservation(reservation["id"])
        self.assertEqual(persisted["ticket_id"], original["ticket_id"])

    def test_expired_payment_after_rebooking_preserves_new_buyers_ticket(self):
        old = self.store.reserve(self.event_id, 1)
        self.assertEqual(old["expires_at"], self.clock.now + 600)
        self.clock.now = old["expires_at"] - 1
        self.assertEqual(self.seat_status(1), "held")
        self.clock.now += 1
        self.assertEqual(self.seat_status(1), "available")
        self.assertEqual(self.store.get_reservation(old["id"])["status"], "expired")
        new = self.store.reserve(self.event_id, 1)
        paid = self.store.pay(new["id"], uuid4().hex)

        late_id = uuid4().hex
        late = self.store.pay(old["id"], late_id)
        self.assertEqual(late["status"], "refund_required")
        self.assertIsNone(late["ticket_id"])
        self.assertEqual(self.store.pay(old["id"], late_id), late)
        self.assertIsNone(self.store.get_reservation(old["id"])["ticket_id"])
        current = self.store.get_reservation(new["id"])
        self.assertEqual(current["ticket_id"], paid["ticket_id"])
        self.assertEqual(self.seat_status(1), "sold")

    def test_payment_id_cannot_be_applied_to_another_reservation(self):
        first = self.store.reserve(self.event_id, 1)
        second = self.store.reserve(self.event_id, 2)
        payment_id = uuid4().hex
        paid = self.store.pay(first["id"], payment_id)
        with self.assertRaises(DomainError) as conflict:
            self.store.pay(second["id"], payment_id)

        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(self.store.pay(first["id"], payment_id), paid)
        self.assertEqual(self.store.get_reservation(second["id"])["status"], "held")
        self.assertIsNone(self.store.get_reservation(second["id"])["ticket_id"])

    def test_ticket_and_payment_receipt_survive_a_new_store(self):
        reservation = self.store.reserve(self.event_id, 1)
        payment_id = uuid4().hex
        original = self.store.pay(reservation["id"], payment_id)
        self.store = Store(self.database, clock=self.clock)
        self.store.initialize()
        self.clock.now += 86_400

        persisted = self.store.get_reservation(reservation["id"])
        self.assertEqual(persisted["status"], "paid")
        self.assertEqual(persisted["ticket_id"], original["ticket_id"])
        self.assertEqual(self.store.pay(reservation["id"], payment_id), original)
        self.assertEqual(self.seat_status(1), "sold")

    def test_http_booking_and_seat_conflict(self):
        server = build_server(self.store, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        def request(method, path, body=None):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            try:
                connection.request(
                    method,
                    path,
                    body=json.dumps(body) if body is not None else None,
                    headers={"Content-Type": "application/json"},
                )
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        status, event = request("POST", "/events", {
            "name": "Evening show", "seat_count": 1, "price_cents": 1400,
        })
        self.assertEqual(status, 201)
        path = f"/events/{event['id']}/reservations"
        status, reservation = request("POST", path, {"seat_number": 1})
        self.assertEqual(status, 201)
        self.assertEqual(reservation["status"], "held")
        status, _ = request("POST", path, {"seat_number": 1})
        self.assertEqual(status, 409)
        status, paid = request("POST", "/payments", {
            "reservation_id": reservation["id"], "payment_id": uuid4().hex,
        })
        self.assertEqual(status, 200)
        self.assertEqual(paid["status"], "captured")
        status, result = request("GET", f"/reservations/{reservation['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(result["ticket_id"], paid["ticket_id"])


class SQLiteBookings(BookingCases, unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = str(Path(directory.name) / "bookings.sqlite3")
        super().setUp()


@unittest.skipUnless(
    os.environ.get("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL for PostgreSQL"
)
class PostgresBookings(BookingCases, unittest.TestCase):
    def setUp(self):
        self.database = os.environ["TEST_DATABASE_URL"]
        super().setUp()


if __name__ == "__main__":
    unittest.main()
