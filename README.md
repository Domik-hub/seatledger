# SeatLedger

A concert has one seat left. A hundred buyers try to reserve it. SeatLedger gives one buyer a ten-minute hold, returns a conflict to the other 99, and records who gets the ticket when payment confirmations arrive late or twice.

## Try the race

From the repository root, run this with Python 3.11 or newer. The demo starts a local HTTP server on a free port and creates a temporary SQLite database. No installation or setup is required beyond Python.

```sh
python -m seatledger.demo
```

The demo sends 100 simultaneous HTTP requests, advances its own clock to the winning hold's expiry time, and lets a second buyer reserve and pay. It checks all three outcomes and exits with an error if any check fails.

```text
Last-seat race     100 requests / 1 hold / 99 conflicts
Payment replay     Both confirmations returned ticket <ticket ID>
Late confirmation  Refund required for the first buyer. The second buyer keeps the ticket.
```

## Run the API

```sh
python -m seatledger.server
```

The server listens on `127.0.0.1:8000` and stores data in `seatledger.db`. Use `--port` or `--database` to choose another port or file. Send JSON request bodies with `Content-Type: application/json`.

| Method | Path | Request body or result |
| --- | --- | --- |
| POST | `/events` | `{"name":"Midnight Sessions","seat_count":20,"price_cents":2500}` creates an event with numbered seats. |
| GET | `/events/{event_id}` | Returns each seat as `available`, `held`, or `sold`. |
| POST | `/events/{event_id}/reservations` | `{"seat_number":1}` returns a reservation and its expiry as a Unix timestamp. |
| GET | `/reservations/{reservation_id}` | Returns the reservation status and the ticket ID once paid. |
| POST | `/payments` | `{"reservation_id":"<reservation ID>","payment_id":"charge-001"}` records a simulated payment confirmation. |
| GET | `/health` | Returns `{"status":"ok"}` while the HTTP server is running. |

Creating an event or a hold returns HTTP 201. An unavailable seat returns HTTP 409 with the error code `seat_unavailable`. The payment endpoint returns HTTP 200 with a receipt for either a captured payment or a payment requiring a refund. A payment ID reused on a different reservation returns HTTP 409 with `payment_id_conflict`.

## How one seat gets one ticket

Every seat has a permanent row identified by `(event_id, number)`. Reserving and paying both take a lock before deciding what happens to that seat. PostgreSQL locks the seat row with `SELECT ... FOR UPDATE`. SQLite serializes writers with `BEGIN IMMEDIATE`. A partial unique index on `(event_id, seat_number)` allows at most one reservation in the `held` or `paid` state. Historical, expired reservations remain available for payment reconciliation.

| Starting state | Operation | Result |
| --- | --- | --- |
| Available | Reserve | A ten-minute hold starts. |
| Held, before expiry | First payment | Payment and ticket commit together. The seat becomes sold. |
| Held, at or after expiry | Reserve again | The old reservation expires. The new buyer gets a fresh hold. |
| Expired | Payment arrives | A `refund_required` receipt records the charge. Seat ownership stays with the current buyer. |
| Paid | Replay the same payment ID | Return the original ticket. |
| Paid | A different payment arrives | Record the additional charge as `refund_required`. |

Availability reads check the deadline directly. The next write to the seat can retire the expired hold in the same transaction. This allows rebooking at the deadline without a cleanup job. Payment IDs are unique across reservations, and a second partial unique index allows one captured payment per reservation.

## Run the checks

```sh
python -m unittest discover -v
```

SQLite tests use fresh files. To run the same suite against PostgreSQL, create a dedicated test database, install the driver with `python -m pip install -r requirements-postgres.txt`, and set `TEST_DATABASE_URL` to its connection URL. The suite creates tables and test records in that database. Set `DATABASE_URL` to use PostgreSQL when running the regular API. GitHub Actions provisions PostgreSQL 16, runs both database suites, then exercises the HTTP demo.

## Scope

The API models seat allocation and payment reconciliation. Its local simulator accepts a payment ID and uses the event's published price in integer cents. A `refund_required` receipt is a durable record for follow-up. Real money movement, provider signature verification, and user accounts are outside this demo.
