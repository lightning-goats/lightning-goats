"""Loopback-only server. Can read only the sanitized HOME publication."""

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl

sys.path.insert(0, str(Path(__file__).resolve().parent))
from event_contract import ARGS, TYPES

PUBLIC = Path("/run/lg-event-project/latest")
ROOT = "/agents/v1/events"
STREAM = ROOT + "/stream"
MAX_STREAMS = 32
active = 0
streams = 0


class Publication:
    inode = None
    pinned = None

    def read(self):
        with PUBLIC.open("rb") as f:
            stat = os.fstat(f.fileno())
            if abs(time.time() - stat.st_mtime) > 12:
                raise OSError("stale")
            identity = (stat.st_ino, stat.st_size)
            if identity != self.inode:
                self.batch = json.load(f)
                self.inode = identity
                if self.pinned is not None:
                    os.close(self.pinned)
                self.pinned = os.dup(f.fileno())
            return self.batch, int(stat.st_mtime)


cache = Publication()


def parse(path, last):
    route, _, query = path.partition("?")
    if route not in (ROOT, STREAM) or len(query) > 512:
        raise ValueError()
    fields = parse_qsl(
        query, strict_parsing=True, keep_blank_values=True, max_num_fields=4
    )
    args = dict(fields)
    if len(fields) != len(args) or args.keys() - ARGS.keys():
        raise ValueError()
    if route == STREAM and last:
        args["after"] = last
    for name in ("after", "pubkey"):
        if name in args and not re.fullmatch(ARGS[name]["pattern"], args[name]):
            raise ValueError()
    if "type" in args and args["type"] not in TYPES:
        raise ValueError()
    if not re.fullmatch("[1-9][0-9]?|100", args.get("limit", "50")):
        raise ValueError()
    args["limit"] = int(args.get("limit", "50"))
    return route, args


def replay(batch, observed, args):
    head, epoch, events = batch["head"], batch["epoch"], batch["events"]
    floor = head - len(events)
    after = args.get("after")
    pos = head
    if after:
        token, seq = after.split("-")
        pos = int(seq)
        if token != epoch or not floor <= pos <= head:
            return 410, dict(reset_required=True, gap=True, snapshot_url=ROOT)
    selected = []
    for event in events[pos - floor :]:
        pos = event["sequence"]
        if all(event[k] == args[k] for k in ("type", "pubkey") if k in args):
            selected.append(event)
            if len(selected) == args["limit"]:
                break
    snapshot = None if after else batch["snapshot"]
    if snapshot and "pubkey" in args:
        snapshot = dict(
            snapshot, members=[m for m in snapshot["members"] if m == args["pubkey"]]
        )
    return 200, dict(
        version=1,
        cursor=f"{epoch}-{pos}",
        more=pos < head,
        as_of=observed,
        stale=False,
        reset_required=False,
        coverage=dict(
            since=batch["since"],
            oldest_after=f"{epoch}-{floor}",
            head=f"{epoch}-{head}",
            targets="sampled"
            if batch["snapshot"]["targets"] is not None
            else "unknown",
        ),
        snapshot=snapshot,
        events=selected,
    )


def page(args):
    try:
        return replay(*cache.read(), args)
    except (OSError, ValueError):
        return 503, dict(stale=True, retry_after=15)


def encode(data):
    return json.dumps(data, separators=(",", ":")).encode()


async def send(writer, body):
    writer.write(body)
    await asyncio.wait_for(writer.drain(), 3)


async def response(writer, status, data):
    body = encode(data)
    await send(
        writer,
        f"HTTP/1.1 {status} Response\r\nContent-Type: application/json\r\nCache-Control: no-store\r\nConnection: close\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        + body,
    )


async def stream(writer, args, data, reader=None):
    await send(
        writer,
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\nX-Accel-Buffering: no\r\nConnection: close\r\n\r\nretry: 5000\n\n",
    )
    start = beat = time.monotonic()
    while time.monotonic() - start < 600 and not (reader and reader.at_eof()):
        for event in data["events"]:
            await send(
                writer,
                f"id: {event['cursor']}\nevent: {event['type']}\ndata: ".encode()
                + encode(event)
                + b"\n\n",
            )
        if data["snapshot"] is not None or (
            not data["events"] and data["cursor"] != args.get("after")
        ):
            name = "snapshot" if data["snapshot"] is not None else "checkpoint"
            await send(
                writer,
                f"id: {data['cursor']}\nevent: {name}\ndata: ".encode()
                + encode(data)
                + b"\n\n",
            )
        args["after"] = data["cursor"]
        if time.monotonic() - beat >= 10:
            await send(writer, b": heartbeat\n\n")
            beat = time.monotonic()
        await asyncio.sleep(0.1 if data["more"] else 1)
        status, data = page(args)
        if status != 200:
            await send(writer, b"event: control\ndata: " + encode(data) + b"\n\n")
            break


async def handle(reader, writer):
    global active, streams
    active += 1
    try:
        if active > 48:
            return await response(writer, 429, {})
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            request, *headers = raw.decode("ascii").split("\r\n")
            method, path, version = request.split()
            if method != "GET":
                return await response(writer, 405, {})
            last = [
                h.partition(":")[2].strip()
                for h in headers
                if h.lower().startswith("last-event-id:")
            ]
            if len(last) > 1:
                raise ValueError()
            route, args = parse(path, last[0] if last else None)
        except (ValueError, asyncio.LimitOverrunError):
            return await response(writer, 400, {})
        status, data = page(args)
        if route == ROOT or status != 200:
            return await response(writer, status, data)
        if streams >= MAX_STREAMS:
            return await response(writer, 429, {})
        streams += 1
        try:
            await stream(writer, args, data, reader)
        finally:
            streams -= 1
    except (TimeoutError, OSError, asyncio.IncompleteReadError):
        pass
    finally:
        active -= 1
        writer.transport.abort() if writer.transport.get_write_buffer_size() > 65536 else writer.close()


async def main():
    server = await asyncio.start_server(
        handle, "127.0.0.1", 8011, limit=4096, backlog=32
    )
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
