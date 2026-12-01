"""HTTP interface for the local SeatLedger demo."""

import argparse
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .store import DomainError, Store


MAX_BODY_BYTES = 16_384
LOG = logging.getLogger(__name__)


class RequestError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def text_field(body, key, max_length):
    value = body.get(key)
    if not isinstance(value, str) or not (
        1 <= len(value) <= max_length and value.isprintable() and value.strip() == value
    ):
        raise RequestError(
            400, "invalid_field",
            f"{key} must be 1 to {max_length} printable characters without surrounding spaces.",
        )
    return value


def integer_field(body, key, maximum):
    value = body.get(key)
    if type(value) is not int or not 1 <= value <= maximum:
        raise RequestError(400, "invalid_field", f"{key} must be an integer from 1 to {maximum}.")
    return value


class SeatLedgerServer(ThreadingHTTPServer):
    request_queue_size = 256

    def __init__(self, address, store):
        self.store = store
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: SeatLedgerServer
    server_version = "SeatLedger/1.0"

    def log_message(self, format, *args):
        LOG.info("%s %s", self.client_address[0], (format % args).encode("unicode_escape").decode())

    def read_object(self, fields):
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "unsupported_media_type", "Send an application/json body.")
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(400, "invalid_body", "Send a request with a Content-Length header.")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            raise RequestError(400, "invalid_body", "Send a single numeric Content-Length header.")
        normalized = lengths[0].lstrip("0") or "0"
        if len(normalized) > len(str(MAX_BODY_BYTES)) or int(normalized) > MAX_BODY_BYTES:
            raise RequestError(413, "body_too_large", "The request body exceeds 16 KiB.")
        try:
            body = json.loads(self.rfile.read(int(normalized)).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise RequestError(400, "invalid_json", "Send valid UTF-8 JSON.") from None
        if not isinstance(body, dict) or set(body) != set(fields):
            expected = ", ".join(fields)
            raise RequestError(400, "invalid_fields", f"Expected a JSON object with fields {expected}.")
        return body

    def dispatch(self):
        path = self.path.partition("?")[0].strip("/")
        parts = path.split("/") if path else []
        store = self.server.store
        match self.command, parts:
            case "GET", []:
                return 200, {"service": "SeatLedger", "endpoints": [
                    "GET /health", "POST /events", "GET /events/{event_id}",
                    "POST /events/{event_id}/reservations",
                    "GET /reservations/{reservation_id}", "POST /payments",
                ]}
            case "GET", ["health"]:
                return 200, {"status": "ok"}
            case "POST", ["events"]:
                body = self.read_object(("name", "seat_count", "price_cents"))
                return 201, store.create_event(
                    text_field(body, "name", 120),
                    integer_field(body, "seat_count", 1000),
                    integer_field(body, "price_cents", 10_000_000),
                )
            case "GET", ["events", event_id]:
                return 200, store.get_event(event_id)
            case "POST", ["events", event_id, "reservations"]:
                body = self.read_object(("seat_number",))
                return 201, store.reserve(event_id, integer_field(body, "seat_number", 1000))
            case "GET", ["reservations", reservation_id]:
                return 200, store.get_reservation(reservation_id)
            case "POST", ["payments"]:
                body = self.read_object(("reservation_id", "payment_id"))
                return 200, store.pay(
                    text_field(body, "reservation_id", 128), text_field(body, "payment_id", 128),
                )
            case _:
                raise RequestError(404, "route_not_found", "No route matches this method and path.")

    def handle_api(self):
        try:
            status, data = self.dispatch()
        except (RequestError, DomainError) as exc:
            status, data = exc.status, {"error": {"code": exc.code, "message": str(exc)}}
        except Exception:
            LOG.exception("Unexpected failure while processing an API request")
            status, data = 500, {"error": {"code": "internal_error", "message": "The request failed."}}
        self.respond(status, data)

    do_GET = do_POST = handle_api

    def respond(self, status, data):
        payload = json.dumps(data, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_error(self, code, message=None, explain=None):
        self.respond(code, {"error": {"code": "http_error", "message": self.responses[code][0]}})


def build_server(store, host="127.0.0.1", port=8000):
    """Bind an HTTP server to an initialized store. Port zero selects a free port."""
    return SeatLedgerServer((host, port), store)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default=os.getenv("DATABASE_URL") or "seatledger.db")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    store = Store(args.database)
    store.initialize()
    with build_server(store, args.host, args.port) as server:
        print(f"SeatLedger listening on http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
