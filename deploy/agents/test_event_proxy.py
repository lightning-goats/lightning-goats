"""Disposable loopback nginx pair. No live services, keys or state."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
from http.client import HTTPConnection
import unittest
from unittest.mock import patch

import httpx
import herd
import project_events as p
import serve_events as s

HERE = Path(__file__).resolve().parent


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(
    shutil.which("nginx") and shutil.which("openssl"), "requires nginx and openssl"
)
class Edge(unittest.IsolatedAsyncioTestCase):
    async def test_tls_sse(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with (
                patch.object(s, "PUBLIC", path / "public"),
                patch.object(s, "cache", s.Publication()),
            ):
                try:
                    await self.exercise(path)
                finally:
                    if s.cache.pinned is not None:
                        os.close(s.cache.pinned)

    async def exercise(self, path):
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                "key",
                "-out",
                "cert",
            ],
            cwd=path,
            check=True,
            stderr=subprocess.PIPE,
        )
        upstream = await asyncio.start_server(s.handle, "127.0.0.1", 0, limit=4096)
        self.addAsyncCleanup(upstream.wait_closed)
        self.addCleanup(upstream.close)
        home, edge, local = port(), port(), port()
        origin = f"proxy_pass http://127.0.0.1:{home};"

        def snippet(name):
            return (
                (HERE / (name + ".conf.example"))
                .read_text()
                .replace("include /etc/nginx/snippets/lg-events-origin.conf;", origin)
            )

        home_conf = snippet("home-events").replace(
            ":8011", ":" + str(upstream.sockets[0].getsockname()[1])
        )
        (path / "nginx.conf").write_text(f"""
            daemon off;
            pid {path}/pid;
            error_log stderr error;
            events {{ worker_connections 128; }}
            http {{
                access_log off;
                proxy_temp_path {path}/proxy;
                client_body_temp_path {path}/body;
                fastcgi_temp_path {path}/fastcgi;
                scgi_temp_path {path}/scgi;
                uwsgi_temp_path {path}/uwsgi;
                {snippet("zones")}
                server {{ listen 127.0.0.1:{home}; proxy_http_version 1.1;
                    if ($http_cookie != "") {{ return 403; }}
                    if ($http_authorization != "") {{ return 403; }}
                    if ($content_length != "") {{ return 403; }}
                    {home_conf}
                    location / {{ return 404; }}
                }}
                {snippet("lg1-events-mcp").replace(":8012", ":" + str(local))}
                server {{ listen 127.0.0.1:{edge} ssl;
                    ssl_certificate {path}/cert;
                    ssl_certificate_key {path}/key;
                    {snippet("lg1-events")}
                    location / {{ return 404; }}
                }}
            }}
        """)
        cmd = ["nginx", "-e", "stderr", "-p", str(path), "-c", str(path / "nginx.conf")]
        subprocess.run(cmd + ["-t"], check=True)
        proc = subprocess.Popen(cmd)
        try:
            await asyncio.sleep(0.15)
            async with httpx.AsyncClient(
                base_url=f"https://127.0.0.1:{edge}",
                headers={"Host": herd.HOST},
                trust_env=False,
                verify=ssl.create_default_context(cafile=str(path / "cert")),
                timeout=14,
            ) as client:
                epoch = "c" * 32
                data = dict(
                    epoch=epoch,
                    head=0,
                    since=100,
                    snapshot=dict(targets={}, members=[]),
                    events=[],
                )
                p.publish(s.PUBLIC, data)
                synced = await client.request(
                    "GET",
                    s.ROOT,
                    headers={"Cookie": "fixture=1", "Authorization": "fixture"},
                    content=b"fixture",
                )
                self.assertEqual(synced.status_code, 200)
                self.assertEqual(synced.headers["referrer-policy"], "no-referrer")
                self.assertEqual(synced.headers["cache-control"], "no-store")
                self.assertEqual(synced.headers["x-content-type-options"], "nosniff")
                self.assertNotIn("access-control-allow-credentials", synced.headers)
                snap = synced.json()
                cursor = snap["cursor"]
                with patch.object(
                    herd,
                    "HTTPConnection",
                    lambda host, port, timeout: HTTPConnection(
                        host, local, timeout=timeout
                    ),
                ):
                    self.assertEqual(
                        await asyncio.to_thread(herd.get_agent_events), snap
                    )
                # Commit after snapshot and before stream attach.
                events = [
                    dict(
                        type="cyberherd.member_joined",
                        sequence=i,
                        cursor=f"{epoch}-{i}",
                        id=str(i),
                        pubkey=letter * 64,
                    )
                    for i, letter in enumerate("ab", 1)
                ]
                data.update(head=2, events=events)
                p.publish(s.PUBLIC, data)
                async with (
                    client.stream(
                        "GET",
                        s.STREAM + "?pubkey=" + "a" * 64 + "&after=" + epoch + "-2",
                        headers={"Last-Event-ID": cursor},
                    ) as a,
                    client.stream(
                        "GET", s.STREAM + "?pubkey=" + "b" * 64 + "&after=" + cursor
                    ) as b,
                ):
                    self.assertEqual(a.headers["access-control-allow-origin"], "*")
                    self.assertEqual(a.headers["content-type"], "text/event-stream")

                    async def first(lines):
                        async for line in lines:
                            if line.startswith("data: "):
                                return json.loads(line[6:])

                    lines = a.aiter_lines()
                    self.assertEqual(await asyncio.wait_for(first(lines), 2), events[0])
                    self.assertEqual(
                        await asyncio.wait_for(first(b.aiter_lines()), 2), events[1]
                    )
                    self.assertEqual((await client.get(s.STREAM)).status_code, 429)
                    self.assertEqual(
                        (await client.get(s.ROOT + "?after=" + cursor)).json()[
                            "events"
                        ],
                        events,
                    )

                    async def beat():
                        async for line in lines:
                            if line.startswith(": heartbeat"):
                                return True

                    self.assertTrue(await asyncio.wait_for(beat(), 12))
                await asyncio.sleep(0.15)
                self.assertEqual(
                    (await client.get(s.ROOT + "?limit=0")).status_code, 400
                )
                self.assertEqual(
                    (await client.get(s.ROOT + "?after=" + epoch + "-3")).status_code,
                    410,
                )
                self.assertEqual((await client.post(s.ROOT)).status_code, 405)
                os.utime(s.PUBLIC, (1, 1))
                self.assertEqual((await client.get(s.ROOT)).status_code, 503)
                burst = [await client.get(s.ROOT) for _ in range(15)]
                self.assertIn(429, [r.status_code for r in burst])
        finally:
            proc.terminate()
            proc.wait(timeout=3)
