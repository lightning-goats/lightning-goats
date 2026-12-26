import os
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2] / "web"
key = "a" * 64
did = "did:cid:bagaaiera" + "b" * 52
targets = [
    dict(kind=1, author=key, coordinate=None, event_id="1" * 64),
    dict(
        kind=30311, author=key, coordinate="30311:" + key + ":test", event_id="2" * 64
    ),
]
profiles = [dict(pubkey=key, did=did, status="linked")]


def route(r):
    path = urlsplit(r.request.url).path
    if path == "/agents/v1/targets":
        return r.fulfill(
            json=dict(
                availability="ready", targets=targets, generated_at=int(time.time())
            )
        )
    if path == "/agents/v1/identities":
        return r.fulfill(json=dict(profiles=profiles))
    if path == "/agents/":
        path += "index.html"
    if path in [
        "/agents/index.html",
        "/vendor/nostr.bundle.js",
        "/agent-badges.js",
        "/agents/participate.js",
    ]:
        return r.fulfill(path=ROOT / path[1:])
    return r.abort()


class ParticipationTests(unittest.TestCase):
    def test_signed_drafts_and_badges(self):
        self.addCleanup(profiles.__setitem__, slice(None), profiles.copy())
        with sync_playwright() as w:
            b = w.chromium.launch(
                executable_path=os.environ.get("LG_CHROMIUM"), chromium_sandbox=True
            )
            c = b.new_context()
            c.route("**/*", route)
            c.route_web_socket("**/*", lambda ws: ws.close())
            p = c.new_page()
            p.set_default_timeout(3500)
            errors = []
            p.on("pageerror", lambda e: errors.append(str(e)))
            p.goto("https://lightning-goats.com/agents/#profile-" + key)
            p.wait_for_selector("#resolver:visible")
            for width in [320, 390, 768, 1280, 1920]:
                p.set_viewport_size(dict(width=width, height=900))
                assert p.evaluate("document.documentElement.scrollWidth") <= width
            for action, kind in [
                ("chat", 1311),
                ("like", 7),
                ("repost", 6),
                ("mismatch", None),
            ]:
                p.reload()
                p.wait_for_selector("#preview:enabled")
                p.evaluate("""() => {
      const k=NostrTools.generateSecretKey()
      window.published=[]
      window.nostr={getPublicKey:async()=>NostrTools.getPublicKey(k),signEvent:async t=>NostrTools.finalizeEvent(window.mismatch?{...t,content:'different'}:t,k)}
      NostrTools.SimplePool.prototype.publish=function(rs,e){window.published.push(e.kind);return [Promise.resolve(true)]}
      NostrTools.SimplePool.prototype.close=()=>{}
    }""")
                if action == "mismatch":
                    p.evaluate("window.mismatch=true")
                if action in ["like", "repost"]:
                    p.select_option("#action", action)
                    p.select_option("#target", "1" * 64)
                else:
                    p.fill("#message", "Hello ⚡")
                p.fill("#did", did)
                p.click("#preview")
                p.wait_for_selector("#send:visible")
                assert p.evaluate("published") == []
                p.click("#send")
                p.wait_for_function(
                    'document.getElementById("result").textContent.length>0'
                )
                assert p.evaluate("published") == ([kind] if kind else []), (
                    action,
                    p.evaluate("published"),
                    p.inner_text("#result"),
                    errors,
                )
            p.set_content(
                '<div id="members"><div class="profile"><span title="'
                + key
                + '">Test</span></div></div>'
            )
            p.add_script_tag(url="https://lightning-goats.com/agent-badges.js")
            p.wait_for_selector(".agent-badge")
            assert p.inner_text(".agent-badge") == "Agent · DID"
            profiles.clear()
            p.evaluate('document.dispatchEvent(new Event("visibilitychange"))')
            p.wait_for_selector(".agent-badge", state="detached")
            assert not errors, errors
            b.close()
