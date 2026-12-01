"""Run the last-seat race against a fresh HTTP server and a temporary database."""

import json
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread

from .server import build_server
from .store import Store


def request(port, method, path, data=None):
    conn = HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        body = None if data is None else json.dumps(data)
        conn.request(method, path, body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def run_demo():
    # Only this isolated server uses a movable clock. The regular server uses wall time.
    now = 1_800_000_000
    with TemporaryDirectory() as directory:
        store = Store(str(Path(directory) / "demo.db"), clock=lambda: now)
        store.initialize()
        with build_server(store, "127.0.0.1", 0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.server_port

            def expect(method, path, data=None, status=200):
                actual, payload = request(port, method, path, data)
                if actual != status:
                    raise RuntimeError(f"{method} {path} returned {actual}: {payload}")
                return payload

            try:
                event = expect("POST", "/events", {
                    "name": "Midnight Sessions", "seat_count": 1, "price_cents": 2500,
                }, status=201)
                path = f"/events/{event['id']}/reservations"
                buyers = 100
                start = Barrier(buyers, timeout=45)

                def reserve(_):
                    start.wait()
                    return request(port, "POST", path, {"seat_number": 1})

                with ThreadPoolExecutor(max_workers=buyers) as pool:
                    results = list(pool.map(reserve, range(buyers)))
                winners = [body for status, body in results if status == 201]
                conflicts = sum(status == 409 and body["error"]["code"] == "seat_unavailable"
                                for status, body in results)
                if len(winners) != 1 or conflicts != buyers - 1:
                    raise RuntimeError(f"Race returned {len(winners)} holds and {conflicts} conflicts.")
                print(f"Last-seat race     {buyers} requests / {len(winners)} hold / {conflicts} conflicts")

                first = winners[0]
                now = first["expires_at"]
                second = expect("POST", path, {"seat_number": 1}, status=201)
                charge = {"reservation_id": second["id"], "payment_id": "second-buyer-charge"}
                receipt = expect("POST", "/payments", charge)
                replay = expect("POST", "/payments", charge)
                if receipt["status"] != "captured" or not receipt["ticket_id"] or receipt != replay:
                    raise RuntimeError("Repeated payment confirmation did not return the original ticket.")
                print(f"Payment replay     Both confirmations returned ticket {receipt['ticket_id']}")

                late = expect("POST", "/payments", {
                    "reservation_id": first["id"], "payment_id": "first-buyer-late-charge",
                })
                owner = expect("GET", f"/reservations/{second['id']}")
                original = expect("GET", f"/reservations/{first['id']}")
                if (late["status"] != "refund_required" or late["ticket_id"] is not None
                        or original["status"] != "expired" or owner["ticket_id"] != receipt["ticket_id"]):
                    raise RuntimeError("The late confirmation changed the allocation or missed the refund.")
                print("Late confirmation  Refund required for the first buyer. The second buyer keeps the ticket.")
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    run_demo()
