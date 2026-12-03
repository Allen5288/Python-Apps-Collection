"""37 — Streaming a CSV export with StreamingResponse: rows out, memory flat.

Example 19 streamed JSON Lines and 20 streamed server-sent events.
This file is the third streaming shape, and the one a real shop or
clinic reaches for first: a CSV report the user downloads. The
owner of "Ponds & Pine" wants the whole order history as a
spreadsheet; the report is too big to build as one string in memory
and too slow to make the browser wait for, so the server streams it
row by row.

Why stream instead of building the file first:

- **Memory stays flat.** The generator yields one row at a time and
  the rows already sent are gone. A 100,000-row export costs one
  row of memory, not a 100,000-row string. Building the whole CSV
  first (``"".join(...)`` or a ``StringIO`` you keep growing) costs
  the full file, and on a small container that is the difference
  between a download and an out-of-memory kill.
- **The first byte arrives fast.** The browser starts downloading
  after the first row, not after the last. The user sees progress
  instead of a spinner that says nothing for ten seconds.
- **The code is honest about what it is doing.** A generator that
  yields rows says "this is a sequence, read it as it comes";
  a list says "I have it all already". When the rows come from a
  database cursor, the generator is the shape the data already has.

Three rules that decide whether a streamed response is correct:

- **Validate before you stream.** Once the first chunk is sent the
  status code is fixed at 200 — a bad ``min_total`` discovered
  halfway through cannot become a 422, it can only become a
  truncated file. So every input (``min_total``, ``rows``) is
  validated by FastAPI's ``Query`` before the ``StreamingResponse``
  is built, and the generator only ever reads data that is already
  known good.
- **A failure mid-stream is a truncated file, not an error page.**
  If the generator raises after row 10,000, the client gets 10,000
  rows and a connection that just ends. There is no retry, no error
  JSON, no second chance. So the generator here does nothing that
  can fail halfway: it reads an in-memory list or generates rows
  from a counter, and anything fallible (a database query, a file
  read) would be done — or at least opened and checked — before
  the response starts.
- **Streaming is not a background task.** The request stays open
  until the generator is exhausted, so a stream that takes minutes
  will hit client and proxy timeouts. Stream a report, not a job:
  if the work takes longer than a download should, use the 36
  pattern (202 + pollable task) and let the client fetch the
  finished file instead.

Two mechanics worth knowing:

- **``csv.writer`` needs a buffer per row.** The writer writes
  into a ``StringIO``; each row is written, yielded, and the buffer
  is rewound. The writer also handles the quoting — an item called
  ``Stoneware Mug, speckled`` comes out quoted, so the spreadsheet
  reads it as one cell, not two.
- **A sync generator runs in a threadpool.** Starlette runs a plain
  ``def`` generator off the event loop, so the ``time.sleep`` in
  the chunked-text demo does not block other requests. An
  ``async def`` generator would run on the loop instead; use
  ``asyncio.sleep`` there, never ``time.sleep``.
- **`Content-Disposition: attachment` is what makes it a
  download.** Without it the browser displays the CSV as text.
  With it, the browser offers to save ``orders.csv``.

Run:
    fastapi dev 37_stream_csv_export.py   # -> http://127.0.0.1:8000/docs

Try:
    GET  /export/orders.csv               -> the whole order history as CSV
    GET  /export/orders.csv?min_total=100 -> only the bigger orders
    GET  /export/big.csv?rows=1000        -> 1,000 generated rows, no list in memory
    GET  /export/streamed-text            -> five chunks, arriving one at a time

Try the docs page, then the tests: pytest 37_stream_csv_export.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import csv
import io
import time

from fastapi import FastAPI, Query
from fastapi.responses import StreamingResponse

app = FastAPI(title="37 — Streaming a CSV export with StreamingResponse")

# In-memory orders, guide-example style. In a real service these
# come from a table (17) or a cursor the generator reads row by
# row; the streaming shape does not change, only the source.
ORDERS: list[dict] = [
    {"id": 1, "customer": "Allen", "item": "Stoneware Mug", "qty": 2, "price_aud": 24.00, "ordered": "2026-12-01"},
    {"id": 2, "customer": "Norah", "item": "Linen Tea Towel", "qty": 4, "price_aud": 12.00, "ordered": "2026-12-01"},
    {"id": 3, "customer": "Clare", "item": "Stoneware Mug, speckled", "qty": 1, "price_aud": 28.00, "ordered": "2026-12-02"},
    {"id": 4, "customer": "Charlie", "item": 'Ceramic Vase "Harbour"', "qty": 1, "price_aud": 45.00, "ordered": "2026-12-02"},
    {"id": 5, "customer": "Allen", "item": "Serving Board", "qty": 1, "price_aud": 68.00, "ordered": "2026-12-03"},
    {"id": 6, "customer": "Norah", "item": "Stoneware Mug", "qty": 6, "price_aud": 24.00, "ordered": "2026-12-03"},
]

CSV_HEADER = ["id", "customer", "item", "qty", "price_aud", "line_total_aud", "ordered"]


def _order_row(order: dict) -> list:
    """One order as a CSV row. The line total is computed here, in
    one place, so the export and the tests agree on the number."""
    return [
        order["id"],
        order["customer"],
        order["item"],
        order["qty"],
        f"{order['price_aud']:.2f}",
        f"{order['qty'] * order['price_aud']:.2f}",
        order["ordered"],
    ]


def _iter_csv_rows(rows: list[list]) -> object:
    """Yield the header, then one row at a time. The csv.writer
    writes into a small buffer that is rewound after each row, so
    only one row is ever held in memory — and the writer's quoting
    (commas, quotes inside a field) is correct by construction."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_HEADER)
    yield buffer.getvalue()
    for row in rows:
        buffer.seek(0)
        buffer.truncate(0)
        writer.writerow(row)
        yield buffer.getvalue()


def _generated_row(i: int) -> list:
    return [
        i,
        f"customer-{i % 10}",
        f"Item {i}",
        (i % 5) + 1,
        "10.00",
        f"{((i % 5) + 1) * 10:.2f}",
        "2026-12-01",
    ]


def _iter_big_csv(count: int) -> object:
    """The real big-export generator: header first, then one row
    per iteration, built from the counter and yielded immediately.
    Nothing accumulates — memory is one row, however large
    ``count`` is."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_HEADER)
    yield buffer.getvalue()
    for i in range(1, count + 1):
        buffer.seek(0)
        buffer.truncate(0)
        writer.writerow(_generated_row(i))
        yield buffer.getvalue()


@app.get("/export/orders.csv")
async def export_orders(min_total: float = Query(default=0, ge=0)):
    """Download the order history as CSV. ``min_total`` filters on
    the line total and is validated up front (ge=0) — a negative
    value is a 422 before a single byte is streamed, because after
    streaming starts the status code can no longer change."""
    rows = [_order_row(o) for o in ORDERS if o["qty"] * o["price_aud"] >= min_total]
    return StreamingResponse(
        _iter_csv_rows(rows),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="orders.csv"'},
    )


@app.get("/export/big.csv")
async def export_big(rows: int = Query(default=1000, ge=1, le=100_000)):
    """A big export that never builds a list: rows are generated
    from a counter and streamed one at a time. ``rows`` is capped
    at 100,000 up front — an unbounded export is a denial of
    service the caller gives themselves, and the cap is enforced
    before streaming starts."""
    return StreamingResponse(
        _iter_big_csv(rows),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="big-export.csv"'},
    )


@app.get("/export/streamed-text")
async def streamed_text():
    """Five chunks, arriving one at a time, so the streaming itself
    is visible: watch the response arrive in curl or read it chunk
    by chunk with an HTTP client. The short sleep is the point —
    a streamed response delivers early chunks before the later
    ones exist. A sync generator runs in a threadpool, so the
    sleep does not block other requests."""

    def _chunks():
        for n in range(5):
            yield f"chunk-{n}\n"
            time.sleep(0.05)

    return StreamingResponse(_chunks(), media_type="text/plain")


# ---------------------------------------------------------------------------
# Tests — run: pytest 37_stream_csv_export.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


def _read_csv(response):
    """Parse the streamed body back with the csv module — the same
    parser a spreadsheet uses, so quoting mistakes show up here."""
    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    return list(csv.DictReader(io.StringIO(response.text)))


def test_export_returns_csv_with_attachment_disposition():
    response = client.get("/export/orders.csv")
    assert response.headers["content-disposition"] == 'attachment; filename="orders.csv"'
    rows = _read_csv(response)
    assert len(rows) == len(ORDERS)
    assert rows[0]["customer"] == "Allen"
    assert rows[0]["line_total_aud"] == "48.00"  # 2 x 24.00
    assert rows[5]["line_total_aud"] == "144.00"  # 6 x 24.00


def test_export_min_total_filters_before_streaming():
    rows = _read_csv(client.get("/export/orders.csv?min_total=100"))
    assert [r["id"] for r in rows] == ["6"]  # only the 6 x $24 order clears $100
    assert _read_csv(client.get("/export/orders.csv?min_total=1000")) == []


def test_export_rejects_a_negative_min_total_up_front():
    response = client.get("/export/orders.csv?min_total=-1")
    assert response.status_code == 422


def test_export_quotes_commas_and_quotes_in_item_names():
    rows = _read_csv(client.get("/export/orders.csv"))
    by_id = {r["id"]: r for r in rows}
    # A comma inside a field must not split the row, and a quote
    # inside a field must not break the parse — the csv module on
    # both ends is what guarantees this.
    assert by_id["3"]["item"] == "Stoneware Mug, speckled"
    assert by_id["4"]["item"] == 'Ceramic Vase "Harbour"'
    assert by_id["3"]["line_total_aud"] == "28.00"


def test_big_export_streams_the_requested_number_of_rows():
    response = client.get("/export/big.csv?rows=50")
    assert response.headers["content-disposition"] == 'attachment; filename="big-export.csv"'
    rows = _read_csv(response)
    assert len(rows) == 50
    assert rows[0]["id"] == "1"
    assert rows[-1]["id"] == "50"
    assert rows[9]["customer"] == "customer-0"  # i=10 -> 10 % 10 == 0


def test_big_export_bounds_rows_up_front():
    assert client.get("/export/big.csv?rows=0").status_code == 422
    assert client.get("/export/big.csv?rows=100001").status_code == 422


def test_streamed_text_arrives_as_five_chunks_in_order():
    # client.stream reads the body as it arrives, so the chunk
    # boundaries are visible instead of one buffered string.
    with client.stream("GET", "/export/streamed-text") as response:
        assert response.status_code == 200
        chunks = [chunk for chunk in response.iter_text()]
    assert chunks == [f"chunk-{n}\n" for n in range(5)]
