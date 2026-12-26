"""LG1 only. Store individual receipts locally and serve aggregate scores."""
import asyncio
from email.utils import formatdate, parsedate_to_datetime
import json
import os
import re
import sqlite3
import time

GOATS = ("cosmo", "dexter", "newton", "nova", "rowan")
WIDTH = 41
LIMIT = 1025 * WIDTH


def ledger(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS receipts(
        seq INTEGER PRIMARY KEY, goat TEXT NOT NULL, sats INTEGER NOT NULL CHECK(sats>0))""")
    return db


def totals(db):
    scores = dict.fromkeys(GOATS, 0)
    for goat, sats in db.execute("SELECT goat,sum(sats) FROM receipts GROUP BY goat"):
        if goat not in GOATS or not 0 < sats < 2**53:
            raise ValueError("Unsafe total")
        scores[goat] = sats
    return scores


def ingest(db, response):
    headers, data = response.split(b"\r\n\r\n", 1)
    if headers.split()[1] != b"206":
        raise ValueError("Expected partial response")
    fields = {k.lower(): v.strip() for k, v in
              (h.split(b":", 1) for h in headers.split(b"\r\n")[1:])}
    start, end, size = map(int, re.fullmatch(
        rb"bytes (\d+)-(\d+)/(\d+)", fields[b"content-range"]).groups())
    updated = parsedate_to_datetime(fields[b"last-modified"].decode("ascii")).timestamp()
    last = db.execute("SELECT * FROM receipts ORDER BY seq DESC LIMIT 1").fetchone()
    cursor = last[0] if last else 0
    if (start != cursor * WIDTH or size % WIDTH or not 0 < len(data) <= LIMIT
            or len(data) % WIDTH or end + 1 != start + len(data)
            or end + 1 != min(size, start + LIMIT) or updated > time.time() + 10):
        raise ValueError("Invalid receipt range")
    with db:
        for offset in range(0, len(data), WIDTH):
            line = data[offset:offset+WIDTH]
            seq = cursor + offset // WIDTH
            if seq == 0 and line == b"0".ljust(40) + b"\n":
                continue
            number, name, amount = line.split()
            goat = name.decode("ascii")
            sats = int(amount)
            if (seq == 0 or int(number) != seq or goat not in GOATS or not 0 < sats < 2**53
                    or line != f"{seq:016d} {goat:6s} {sats:016d}\n".encode("ascii")):
                raise ValueError("Invalid receipt")
            if offset == 0:
                if last != (seq, goat, sats):
                    raise ValueError("Receipt history changed")
            else:
                db.execute("INSERT INTO receipts VALUES (?,?,?)", (seq, goat, sats))
        scores = totals(db) if len(data) > WIDTH or not cursor else None
    return scores, updated, end + 1 == size


async def fetch(cursor):
    start = cursor * WIDTH
    host = os.environ["ORIGIN_NAME"]
    port = int(os.environ["ORIGIN_PORT"])
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/curl", "-q", "--silent", "--fail", "--http1.1", "--include",
        "--noproxy", "*", "--tlsv1.3", "--curves", "X25519MLKEM768",
        "--cacert", os.environ["ORIGIN_CA"], "--resolve",
        f"{host}:{port}:{os.environ['ORIGIN_IP']}", "--header", "Host: lightning-goats.com",
        "--range", f"{start}-{start+LIMIT-1}", "--max-time", "4", "--max-filesize", str(LIMIT),
        f"https://{host}:{port}/private-goat-receipts", stdout=asyncio.subprocess.PIPE)
    body, _ = await proc.communicate()
    if proc.returncode:
        raise OSError("Origin unavailable")
    return body


class Board:
    def __init__(self, db):
        self.db = db
        self.scores = totals(db)
        self.updated = 0
        self.change = asyncio.Event()
        self.clients = 0

    def refresh(self, response):
        scores, stamp, complete = ingest(self.db, response)
        if not complete:
            return False
        if scores is None and not self.updated:
            scores = totals(self.db)
        if scores is not None or stamp != self.updated:
            if scores is not None:
                self.scores = scores
            self.updated = stamp
            self.change.set()
            self.change = asyncio.Event()
        return True

    async def follow(self):
        failed = False
        while True:
            try:
                cursor = self.db.execute("SELECT coalesce(max(seq),0) FROM receipts").fetchone()[0]
                if not self.refresh(await fetch(cursor)):
                    continue
                if failed:
                    print("Private feed recovered", flush=True)
                failed = False
            except (OSError, ValueError, KeyError, IndexError, AttributeError, sqlite3.Error) as err:
                if not failed:
                    print("Private feed unavailable", type(err).__name__, flush=True)
                failed = True
            await asyncio.sleep(2 if failed else 0.8)

    async def serve(self, reader, writer):
        self.clients += 1
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            method, path, _ = request.split(b"\r\n", 1)[0].split()
            events = path == b"/goat-scores.events"
            if method != b"GET" or (not events and path != b"/goat-scores.json"):
                writer.write(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
            elif (events and self.clients > 220) or (not self.updated and not any(self.scores.values())):
                writer.write(b"HTTP/1.1 503 Unavailable\r\nConnection: close\r\n\r\n")
            else:
                mime = "text/event-stream" if events else "application/json"
                writer.write(("HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: " + mime +
                              "\r\nLast-Modified: " + formatdate(self.updated, usegmt=True) + "\r\n\r\n").encode())
                if events:
                    await self.stream(reader, writer)
                else:
                    writer.write(json.dumps(self.scores).encode())
            await asyncio.wait_for(writer.drain(), 3)
        except (ConnectionError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            self.clients -= 1
            writer.close()

    async def stream(self, reader, writer):
        # Bound connection life so nginx can gracefully retire old workers.
        until = time.monotonic() + 90
        while not reader.at_eof() and time.monotonic() < until:
            event = self.change
            payload = dict(totals=self.scores, stale=time.time()-self.updated > 12)
            writer.write(b"retry: 1000\ndata: " + json.dumps(payload).encode() + b"\n\n")
            await asyncio.wait_for(writer.drain(), 3)
            try:
                await asyncio.wait_for(event.wait(), 5)
            except TimeoutError:
                pass


async def main():
    board = Board(ledger(os.path.join(os.environ["STATE_DIRECTORY"], "scores.db")))
    server = await asyncio.start_server(board.serve, "127.0.0.1", 8009, limit=4096)
    async with server:
        await asyncio.gather(server.serve_forever(), board.follow())


if __name__ == "__main__":
    asyncio.run(main())
