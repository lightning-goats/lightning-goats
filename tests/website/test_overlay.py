"""Browser-source tests with synthetic WebSocket messages and no external traffic."""
import json
import mimetypes
import os
from pathlib import Path
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2] / "web"
STREAM = "76a209bd-58fb-431b-a76d-3c63cdc9bb1a"


def request_fixtures():
    path = Path(os.environ.get("LG_CASHU_REQUEST_FIXTURES",
                              str(Path(__file__).parent / "fixtures/cashu-requests.json")))
    return json.loads(path.read_text())["requests"]


class OverlayBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        options = {"headless": True, "chromium_sandbox": True}
        if os.environ.get("LG_CHROMIUM"):
            options["executable_path"] = os.environ["LG_CHROMIUM"]
        cls.browser = cls.playwright.chromium.launch(**options)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        context = self.browser.new_context(service_workers="block")
        self.addCleanup(context.close)
        self.page = context.new_page()
        self.errors = []
        self.display_payload = {"weather": None, "market": None}
        self.status_payload = {"mode":"shadow", "gateway_reachable":True, "remote_feeding_enabled":True, "feeder_override_active":False, "feed_credit_sats":999999}
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        context.route("**/*", self.route)
        context.add_init_script("""
            window.socketUrls = [];
            window.WebSocket = class {
                constructor(url) { window.socketUrls.push(url); window.mockSocket = this; }
                close() { this.onclose?.(); }
            };
        """)
        self.page.clock.install()
        self.page.goto("https://lightning-goats.com/overlay.html")
        self.page.wait_for_function("Boolean(window.mockSocket && window.mockSocket.onmessage)")

    def route(self, route):
        url = urlsplit(route.request.url)
        if url.path == "/overlay-data.json":
            route.fulfill(content_type="application/json", body=json.dumps(self.display_payload))
            return
        if url.path == "/api/v1/status":
            route.fulfill(content_type="application/json", body=json.dumps(self.status_payload))
            return
        file = ROOT / url.path.lstrip("/")
        if url.netloc == "lightning-goats.com" and file.is_file() and file.resolve().is_relative_to(ROOT):
            route.fulfill(content_type=mimetypes.guess_type(file)[0] or "text/plain", body=file.read_bytes())
        else:
            route.abort()

    def send(self, payload):
        self.page.evaluate("data => window.mockSocket.onmessage({data: JSON.stringify(data)})", payload)

    def snapshot(self, seq=0, credit=0, **extra):
        self.send({"type": "snapshot", "version": 1, "stream_id": STREAM,
                   "seq": seq, "feed_credit_sats": credit, "threshold_sats": 1000, **extra})

    def interaction(self, seq, roster, occurred_at=201):
        self.send({"type":"cyberherd_message", "seq":seq, "category":"member_added",
                   "interaction_cards":{"occurred_at":occurred_at,"roster":roster,
                                        "member":roster["members"][0]["pubkey"]}})

    def test_cashu_requests_decode_without_case_conversion_at_both_sizes(self):
        import io
        from PIL import Image
        import zxingcpp
        fixtures = request_fixtures()
        for width, height in [(1920, 1080), (1280, 720)]:
            self.page.set_viewport_size({"width": width, "height": height})
            self.page.goto("https://lightning-goats.com/overlay.html?fit=1")
            self.page.wait_for_function("Boolean(window.mockSocket && window.mockSocket.onmessage)")
            for request in fixtures.values():
                self.snapshot(cashu={**request, "enabled": True})
                self.assertTrue(self.page.locator("#cashu-code").is_visible())
                image = Image.open(io.BytesIO(self.page.locator("#cashu-image").screenshot()))
                decoded = zxingcpp.read_barcode(image)
                self.assertIsNotNone(decoded)
                self.assertEqual(decoded.text, request["request"])
                lightning_code = self.page.locator("#qr-code")
                cashu_code = self.page.locator("#cashu-image")
                lightning, cashu = lightning_code.bounding_box(), cashu_code.bounding_box()
                lightning_payload = zxingcpp.read_barcode(Image.open(io.BytesIO(lightning_code.screenshot())))
                self.assertIsNotNone(lightning_payload)
                self.assertEqual(lightning_payload.text, lightning_code.get_attribute("data-lnurl"))
                side = 180 * width / 1920
                for dimension in ("width", "height"):
                    self.assertAlmostEqual(lightning[dimension], side, places=2)
                    self.assertAlmostEqual(cashu[dimension], side, places=2)
                for code in (lightning_code, cashu_code):
                    self.assertEqual(code.evaluate("node => getComputedStyle(node).borderRadius"), "18px")
                lightning_label = self.page.locator("#lightning-label")
                cashu_label = self.page.locator("#cashu-code span")
                for code, label, name in [(lightning, lightning_label, "Lightning"),
                                          (cashu, cashu_label, "Cashu")]:
                    self.assertTrue(label.is_visible())
                    self.assertEqual(label.inner_text(), name)
                    self.assertGreaterEqual(label.bounding_box()["y"], code["y"] + code["height"] - 0.01)
                self.assertAlmostEqual(cashu["x"] + cashu["width"],
                                       lightning["x"] + lightning["width"], places=2)
                lightning_label_box = lightning_label.bounding_box()
                self.assertGreaterEqual(cashu["y"] - lightning_label_box["y"] - lightning_label_box["height"], 20)
                boxes = self.page.locator("#cashu-code, #top-left-container, #qr-code, #feeding-state").evaluate_all("nodes => nodes.map(n => { const r=n.getBoundingClientRect(); return {x:r.x,y:r.y,right:r.right,bottom:r.bottom}; })")
                for index, a in enumerate(boxes):
                    for b in boxes[index+1:]:
                        self.assertTrue(a["right"] <= b["x"] or b["right"] <= a["x"] or a["bottom"] <= b["y"] or b["bottom"] <= a["y"], (a,b))
        self.assertEqual(self.errors, [])

    def test_cashu_invalid_disabled_stale_and_disconnect_do_not_break_credit(self):
        fixture = request_fixtures()["creqA"]
        valid = {**fixture, "enabled": True}
        self.snapshot(seq=2, credit=500, cashu=valid)
        self.snapshot(seq=1, cashu=None)
        self.assertTrue(self.page.locator("#cashu-code").is_visible())
        for metadata in [None, {**valid, "enabled": False}, {**valid, "request": "cashuAfunds"}, {**valid, "request": "creqA" + "A"*2048}, {**valid, "id": "invalid"}]:
            self.snapshot(seq=3, credit=600, cashu=metadata)
            self.assertFalse(self.page.locator("#cashu-code").is_visible())
            self.assertEqual(self.page.locator("#credit").inner_text(), "600 sats credit")
            self.assertEqual(self.page.locator("#qr-image svg").count(), 1)
            self.assertEqual(self.page.locator("#qr-code").bounding_box()["width"], 180)
        self.snapshot(seq=4, cashu=valid)
        self.page.evaluate("window.mockSocket.close()")
        self.assertFalse(self.page.locator("#cashu-code").is_visible())
        connection = self.page.locator("#connection")
        self.assertIn("Disconnected", connection.text_content())
        self.assertEqual(connection.evaluate("node => getComputedStyle(node).clipPath"), "inset(50%)")
        self.assertEqual(self.errors, [])

    def test_two_qrs_cards_long_status_and_payment_effects_do_not_collide(self):
        fixture = request_fixtures()["creqA"]
        def separated():
            boxes = self.page.locator("#cashu-code, #top-left-container, #qr-code, #lightning-label, #feeding-state, #accordion-container, #sats-received-overlay, #feeder-triggered, #bottom-container").evaluate_all("nodes => nodes.filter(n=>n.getClientRects().length && getComputedStyle(n).clipPath === 'none').map(n => {const r=n.getBoundingClientRect(); return {id:n.id,x:r.x,y:r.y,right:r.right,bottom:r.bottom};})")
            for i, a in enumerate(boxes):
                self.assertGreaterEqual(a["x"], 0, a)
                self.assertGreaterEqual(a["y"], 0, a)
                self.assertLessEqual(a["right"], width, a)
                self.assertLessEqual(a["bottom"], height, a)
                for b in boxes[i+1:]:
                    self.assertTrue(a["right"] <= b["x"] or b["right"] <= a["x"] or a["bottom"] <= b["y"] or b["bottom"] <= a["y"], (a,b))
        for width, height in [(1920,1080),(1280,720)]:
            self.status_payload.update(mode="shadow", unresolved_feed_attempt=None)
            self.page.set_viewport_size({"width":width,"height":height})
            self.page.emulate_media(reduced_motion="reduce")
            self.page.goto("https://lightning-goats.com/overlay.html?fit=1")
            self.page.wait_for_function("Boolean(window.mockSocket && window.mockSocket.onmessage)")
            members=[{"rank":i+1,"pubkey":f"{i+1:064x}","display_name":"Long member name " * 4,"amount_sats":"9007199254740993","points":"9007199254740993","share_percent":"1","picture":""} for i in range(10)]
            roster={"owner":"ab"*32,"cycle":1,"revision":1,"capacity":10,"minimum_sats":"10","member_percent":10,"total_members":10,"members":members}
            self.snapshot(seq=0, as_of=200, credit=9007199254740991, cashu={**fixture,"enabled":True}, cyberherd=roster)
            self.interaction(1, roster)
            cards = self.page.locator(".accordion-item")
            self.assertEqual(cards.count(),10)
            scale = width / 1920
            first = cards.nth(0).bounding_box()
            self.assertAlmostEqual(first["x"], 8 * scale, delta=0.02)
            self.assertAlmostEqual(first["y"], 8 * scale, delta=0.02)
            self.assertAlmostEqual(cards.nth(2).bounding_box()["y"], first["y"], delta=0.02)
            self.assertGreater(cards.nth(3).bounding_box()["y"], first["y"] + first["height"])
            separated()
            for seq, source in [(2,"cashu"),(3,"nutzap")]:
                self.send({"type":"sats_received","source_type":"payment_received","source":source,"seq":seq,"feed_credit_sats":1000,"amount_sats":150,"message":"Cashu received"})
                self.assertTrue(self.page.locator("#sats-received-overlay").is_visible())
                self.assertFalse(self.page.locator("#lightning-img").is_visible())
                self.assertTrue(self.page.locator("#cashu-code").is_visible())
                separated()
            self.send({"type":"feeder_trigger","source_type":"feeder_confirmed","seq":4,"feed_credit_sats":0,"message":"Confirmed"})
            self.assertTrue(self.page.locator("#feeder-triggered").is_visible())
            separated()
            self.page.clock.fast_forward(5000)
            self.snapshot(seq=3, cashu={**fixture,"enabled":True}, reset_reason="fixture_goat_layout")
            self.send({"type":"informational","seq":4,"message":"Dexter Rowan Cosmo Newton Nova"})
            self.page.clock.run_for(30)
            self.assertEqual(self.page.locator(".accordion-item").count(),5)
            separated()
            self.status_payload.update(mode="active", unresolved_feed_attempt="pending-fixture")
            self.page.clock.fast_forward(11000)
            self.page.wait_for_function("document.getElementById('feeding-state').dataset.state === 'pending'")
            self.assertEqual(self.page.locator("#feeding-state").evaluate("node => getComputedStyle(node).clipPath"), "inset(50%)")
            self.assertTrue(self.page.locator("#cashu-code").is_visible())
            separated()
        self.assertEqual(self.errors, [])

    def test_credit_confirmation_and_untrusted_text(self):
        self.snapshot(credit=2340)
        self.assertEqual(self.page.locator("#credit").inner_text(), "2,340 sats credit")
        self.assertEqual(self.page.locator("#due").inner_text(), "2 feeds queued")
        self.assertFalse(self.page.locator("main").evaluate("el => el.classList.contains('fed')"))
        self.send({"type": "feeder_trigger", "source_type": "feeder_confirmed", "seq": 1,
                   "feed_credit_sats": 1340, "message": "<img src=x onerror=alert(1)>"})
        self.assertEqual(self.page.locator("#credit").inner_text(), "1,340 sats credit")
        self.assertEqual(self.page.locator("#message img").count(), 0)
        self.assertTrue(self.page.locator("main").evaluate("el => el.classList.contains('fed')"))
        self.send({"type": "feeder_trigger", "source_type": "feeder_confirmed", "seq": 2,
                   "feed_credit_sats": 340, "message": "Confirmed."})
        self.assertEqual(self.page.locator("#progress").get_attribute("aria-valuenow"), "34")
        self.send({"type": "sats_received", "seq": 1, "feed_credit_sats": 9999})
        self.assertEqual(self.page.locator("#credit").inner_text(), "340 sats credit")
        self.assertEqual(self.errors, [])

    def test_resume_suppresses_historical_feed_and_gap_resets(self):
        self.snapshot(seq=4, credit=1340)
        self.page.evaluate("window.mockSocket.close()")
        self.page.wait_for_function("window.socketUrls.length === 2")
        url = self.page.evaluate("window.socketUrls[1]")
        self.assertIn("version=1", url)
        self.assertIn("after=4", url)
        self.send({"type": "resume", "version": 1, "stream_id": STREAM, "after": 4, "through": 5})
        self.send({"type": "feeder_trigger", "source_type": "feeder_confirmed", "seq": 5,
                   "feed_credit_sats": 340, "message": "Historical feed"})
        self.snapshot(seq=5, credit=340)
        self.assertFalse(self.page.locator("main").evaluate("el => el.classList.contains('fed')"))
        self.assertEqual(self.page.locator("#message").inner_text(), "")
        self.send({"type": "sats_received", "seq": 7, "feed_credit_sats": 500})
        self.page.wait_for_function("window.socketUrls.length === 3")
        self.assertNotIn("?", self.page.evaluate("window.socketUrls[2]"))
        self.snapshot(seq=7, credit=500, reset_reason="resume_unavailable")
        self.assertEqual(self.page.locator("#credit").inner_text(), "500 sats credit")
        self.assertEqual(self.errors, [])

    def test_stale_weather_is_not_shown(self):
        self.snapshot()
        self.send({"type": "weather_status", "source_type": "weather_status", "seq": 1,
                   "message": "Old weather", "data": {"observed_at": "2020-01-01T00:00:00Z"}})
        self.assertEqual(self.page.locator("#weather").inner_text(), "")
        now = self.page.evaluate("new Date().toISOString()")
        self.send({"type": "weather_status", "source_type": "weather_status", "seq": 2,
                   "message": "Current weather", "data": {"observed_at": now}})
        self.assertEqual(self.page.locator("#weather").inner_text(), "Current weather")
        self.page.clock.fast_forward(301000)
        self.assertEqual(self.page.locator("#weather").inner_text(), "")
        self.assertEqual(self.errors, [])


    def test_full_hd_transparent_layout_and_branded_canonical_qr(self):
        self.snapshot(credit=2)
        self.assertEqual(self.page.locator("main").evaluate("node => [node.offsetWidth,node.offsetHeight]"), [1920, 1080])
        self.assertEqual(self.page.locator("body").evaluate("node => getComputedStyle(node).backgroundColor"), "rgba(0, 0, 0, 0)")
        self.assertEqual(self.page.locator("#qr-code").evaluate("node => [node.offsetLeft,node.offsetTop,node.offsetWidth,node.offsetHeight]"), [1732, 3, 180, 180])
        self.assertEqual(self.page.locator("#bottom-container").evaluate("node => node.offsetTop+node.offsetHeight"), 1080)
        self.assertIn("998", self.page.locator("#sats_left").inner_text())
        self.assertEqual(self.page.locator("#qr-image svg").count(), 1)
        payload = self.page.locator("#qr-code").get_attribute("data-lnurl")
        self.assertTrue(payload.startswith("LNURL1"))
        self.assertEqual(self.page.locator("#qr-code").get_attribute("href"), "lightning:"+payload)
        chars = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
        words = [chars.index(char) for char in payload.lower().split("1", 1)[1]]
        checksum = 1
        for word in [3,3,3,3,3,0,12,14,21,18,12]+words:
            top = checksum >> 25
            checksum = ((checksum & 0x1ffffff) << 5) ^ word
            for bit, generator in enumerate([0x3b6a57b2,0x26508e6d,0x1ea119fa,0x3d4233dd,0x2a1462b3]):
                if top >> bit & 1:
                    checksum ^= generator
        self.assertEqual(checksum, 1)
        bits = "".join(f"{word:05b}" for word in words[:-6])
        decoded = bytes(int(bits[pos:pos+8],2) for pos in range(0,len(bits)-7,8)).decode()
        self.assertEqual(decoded, "https://lightning-goats.com/.well-known/lnurlp/herd")
        self.assertEqual(self.errors, [])

    def test_funding_payment_without_receipt_text_waits_for_confirmed_feeding(self):
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 60000"))
        self.snapshot(credit=305)
        self.send({"type":"sats_received", "source_type":"payment_received", "seq":1,
                   "feed_credit_sats":1305, "amount_sats":1000})
        self.assertEqual(self.page.locator("#credit").inner_text(), "1,305 sats credit")
        self.assertIn("1,000 sats", self.page.locator("#sats-received-overlay").inner_text())
        self.assertTrue(self.page.locator("#lightning-img").is_visible())
        self.assertEqual(self.page.locator("#message .message").count(), 0)
        self.assertFalse(self.page.locator("#feeder-triggered").is_visible())
        self.send({"type":"feeder_trigger", "source_type":"feeder_confirmed", "seq":2,
                   "feed_credit_sats":305, "message":"Feeding confirmed. 695 sats to go."})
        self.assertTrue(self.page.locator("#feeder-triggered").is_visible())
        self.assertFalse(self.page.locator("#sats-received-overlay").is_visible())
        self.page.clock.fast_forward(4000)
        self.assertEqual(self.page.locator("#credit").inner_text(), "305 sats credit")
        self.assertEqual(self.errors, [])

    def test_owner_pulse_preempts_payment_and_completion_does_not_repeat_effect(self):
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 60000"))
        self.snapshot(credit=999)
        self.send({"type":"sats_received","source_type":"payment_received","seq":1,
                   "amount_sats":10,"feed_credit_sats":1009,"message":"Payment received"})
        attempt = "90dcd1d4-e576-46e8-84e2-7e08aad8d712"
        self.send({"type":"feeder_pulse_started","seq":2,"feed_attempt_id":attempt})
        self.assertTrue(self.page.locator("#feeder-triggered").is_visible())
        self.assertFalse(self.page.locator("#sats-received-overlay").is_visible())
        self.assertEqual(self.page.locator("#credit").inner_text(), "1,009 sats credit")
        self.page.clock.run_for(3100)
        self.send({"type":"feeder_trigger","source_type":"feeder_confirmed","seq":3,
                   "feed_attempt_id":attempt,"feed_credit_sats":9})
        self.assertFalse(self.page.locator("#feeder-triggered").is_visible())
        self.assertEqual(self.page.locator("#credit").inner_text(), "9 sats credit")

    def test_payment_reaching_threshold_never_fakes_a_feed(self):
        # Hold the short spark animation while assertions run, even when the
        # host is busy compiling Rust. Advance it explicitly below.
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 60000"))
        self.snapshot(credit=990)
        payment = {"type":"sats_received", "source_type":"payment_received", "seq":1,
                   "feed_credit_sats":1010, "amount_sats":20, "message":"Thanks, Dexter!",
                   "goats":[{"name":"Dexter", "imageUrl":"javascript:alert(1)"}]}
        self.send(payment)
        self.assertTrue(self.page.locator("#sats-received-overlay").is_visible())
        self.assertIn("20 sats",self.page.locator("#sats-received-overlay").inner_text())
        self.assertEqual(self.page.locator("#sats-received-overlay").get_attribute("data-tier"),"spark")
        self.assertFalse(self.page.locator("#feeder-triggered").is_visible())
        self.assertFalse(self.page.locator("main").evaluate("node=>node.classList.contains('fed')"))
        self.assertEqual(self.page.locator("#progress").get_attribute("aria-valuenow"),"100")
        self.assertTrue(self.page.locator("#lightning-img").is_visible())
        self.page.clock.run_for(20)
        self.assertEqual(self.page.locator(".user-profile-name").inner_text(),"Dexter")
        self.send(payment)
        self.send({"type":"feeder_trigger","source_type":"feeder_confirmed","seq":2,"feed_credit_sats":10,"message":"Confirmed"})
        self.assertTrue(self.page.locator("#feeder-triggered").is_visible())
        self.assertFalse(self.page.locator("#sats-received-overlay").is_visible())
        self.page.clock.fast_forward(4000)
        self.assertEqual(self.page.locator("#credit").inner_text(),"10 sats credit")
        self.assertEqual(self.page.locator("#progress").get_attribute("aria-valuenow"),"1")
        self.assertFalse(self.page.locator("#feeder-triggered").is_visible())
        self.assertEqual(self.errors,[])

    def test_resume_suppresses_old_payment_notice_and_qr_swap(self):
        self.snapshot(seq=2,credit=2)
        self.page.evaluate("window.mockSocket.close()")
        self.page.wait_for_function("window.socketUrls.length === 2")
        self.send({"type":"resume","version":1,"stream_id":STREAM,"after":2,"through":3})
        self.send({"type":"sats_received","source_type":"payment_received","seq":3,"feed_credit_sats":502,"amount_sats":500,"message":"Historical payment"})
        self.snapshot(seq=3,credit=502)
        self.assertFalse(self.page.locator("#lightning-img").is_visible())
        self.assertFalse(self.page.locator("#sats-received-overlay").is_visible())
        self.assertEqual(self.page.locator("#message").inner_text(),"")
        self.assertEqual(self.page.locator("#credit").inner_text(),"502 sats credit")
        self.assertEqual(self.errors,[])

    def test_priced_goal_tracks_allocation_separately_from_physical_queue(self):
        cycle_id = "fa139958-b166-4110-a53b-d8f64bc2bb80"
        goal = {"cycle": {"id": cycle_id, "target_sats": 1250, "credited_sats": 760,
                          "remaining_sats": 490}, "funded_count": 2, "unallocated_sats": 0}
        self.snapshot(credit=2760, threshold_sats=1250, feed_goal=goal,
                      unresolved_feed_attempt=STREAM)
        self.assertIn("490 sats", self.page.locator("#sats_left").inner_text())
        self.assertEqual(self.page.locator("#due").inner_text(), "1 feed queued")
        self.assertEqual(self.page.locator("#progress-percentage").inner_text(), "61%")

        self.send({"type": "feed_goal_changed", "seq": 1,
                   "feed_goal": {"cycle": None, "funded_count": 3, "unallocated_sats": 10}})
        self.assertEqual(self.page.locator("#sats_left").inner_text(), "Waiting for a BTC/USD price · 2 feedings queued")
        self.assertEqual(self.page.locator("#due").inner_text(), "2 feeds queued")
        self.assertEqual(self.errors, [])

    def test_public_display_data_expires_and_status_cannot_overwrite_credit(self):
        self.snapshot(credit=2)
        observed = self.page.evaluate("new Date().toISOString()")
        self.display_payload = {"weather":{"observed_at":observed,"temperature_f":65.66},
            "market":{"observed_at":observed,"price_usd":75000,"source":"OpenHAB BTC_USD_Price"}}
        self.page.clock.run_for(16000)
        self.assertEqual(self.page.locator("#current-temperature").inner_text(),"66 °F")
        self.assertEqual(self.page.locator("#btc-price").inner_text(),"BTC: $75,000")
        self.assertEqual(self.page.locator("#credit").inner_text(),"2 sats credit")
        self.page.clock.run_for(30000)
        self.assertIn("Paused", self.page.locator("#feeding-state").inner_text())
        self.page.clock.fast_forward(301000)
        self.assertEqual(self.page.locator("#current-temperature").inner_text(),"-- °F")
        self.assertEqual(self.page.locator("#btc-price").inner_text(),"BTC: --")
        self.assertEqual(self.errors,[])

    def test_future_roster_cards_are_bounded_sorted_safe_and_resettable(self):
        self.snapshot()
        members = [{"name":f"Member {i}","pubkey":str(i),"amount":i,"picture":"javascript:alert(1)"} for i in range(12)]
        members[-1]["name"] = "<img src=x onerror=alert(1)>"
        self.send({"type":"cyberherd_roster_updated","source_type":"cyberherd_roster_updated","seq":1,
            "members":members,"newest_pubkey":"11"})
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.send({"type":"cyberherd_daily_reset","source_type":"cyberherd_daily_reset","seq":2})
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.assertEqual(self.errors,[])


    def test_only_fresh_accepted_interaction_opens_cards(self):
        roster = {"owner":"ab" * 32,"cycle":1,"revision":1,"capacity":10,"minimum_sats":"10","member_percent":10,"total_members":1,
                  "members":[{"rank":1,"pubkey":"cd" * 32,"display_name":"Alice <img src=x>","amount_sats":"9007199254740993","points":"9007199254740993","share_percent":"10","picture":"javascript:alert(1)"}]}
        self.snapshot(credit=2,cyberherd=roster,as_of=200)
        self.send({"type":"cyberherd_roster","seq":1,**roster})
        self.send({"type":"cyberherd_message","seq":2,"category":"member_added","message":"Operator addition"})
        self.interaction(3, roster, occurred_at=190)
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.send({"type":"resume","version":1,"stream_id":STREAM,"after":3,"through":4})
        self.interaction(4, roster)
        self.snapshot(seq=4, credit=2, cyberherd=roster, as_of=200)
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.interaction(5, roster)
        self.assertEqual(self.page.locator(".accordion-item[data-newest=true]").count(),1)
        self.assertEqual(self.page.locator(".user-profile-name").inner_text(),"Alice <img src=x>")
        self.assertEqual(self.page.locator(".user-profile-name img").count(),0)
        self.assertIn("9,007,199,254,740,993",self.page.locator(".user-profile-zap").inner_text())
        self.assertFalse(self.page.locator("#feeder-triggered").is_visible())
        self.assertFalse(self.page.locator("#sats-received-overlay").is_visible())
        roster.update({"revision":2,"total_members":0,"members":[]})
        self.send({"type":"cyberherd_roster","source_type":"cyberherd_roster","seq":6,**roster})
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.assertEqual(self.page.locator("#credit").inner_text(),"2 sats credit")
        self.assertEqual(self.errors,[])

    def test_actual_logo_branded_qr_decodes_at_obs_size(self):
        import io
        from PIL import Image
        import zxingcpp
        self.snapshot()
        self.page.wait_for_function("document.querySelector('#qr-brand img').naturalWidth > 0")
        image = Image.open(io.BytesIO(self.page.locator("#qr-code").screenshot()))
        decoded = zxingcpp.read_barcode(image)
        self.assertIsNotNone(decoded, "180px QR with the center logo must remain scannable")
        self.assertEqual(decoded.text, self.page.locator("#qr-code").get_attribute("data-lnurl"))

    def test_two_confirmations_preserve_absolute_remainder_during_visual_drain(self):
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 60000"))
        self.snapshot(credit=2340)
        for sequence, credit in [(1,1340),(2,340)]:
            self.send({"type":"feeder_trigger","source_type":"feeder_confirmed","seq":sequence,
                       "feed_credit_sats":credit,"message":"Confirmed."})
        self.page.clock.run_for(3000)
        self.assertTrue(self.page.locator("#feeder-triggered").is_visible())
        self.assertEqual(self.page.locator("#credit").inner_text(),"340 sats credit")
        self.page.clock.run_for(3000)
        self.assertFalse(self.page.locator("#feeder-triggered").is_visible())
        self.assertEqual(self.page.locator("#credit").inner_text(),"340 sats credit")
        self.assertEqual(self.page.locator("#progress").get_attribute("aria-valuenow"),"34")
        self.assertEqual(self.errors,[])


    def test_live_connection_label_hidden_and_override_banner_follows_operator(self):
        self.snapshot(credit=3)
        self.assertEqual(self.page.locator("#connection").get_attribute("data-state"),"live")
        self.assertEqual(self.page.locator("#connection").inner_text(),"")
        self.status_payload.update(mode="canary", feeder_override_active=True)
        self.page.clock.run_for(11000)
        self.assertEqual(self.page.locator("#feeding-state-label").inner_text(),"⏸ Feeder Paused")
        self.assertEqual(self.page.locator("#feeding-state").get_attribute("data-state"),"paused")
        self.assertGreaterEqual(self.page.locator("#feeding-state").evaluate("node=>parseInt(getComputedStyle(node).fontSize)"),28)
        self.status_payload["feeder_override_active"] = False
        self.page.clock.run_for(11000)
        self.assertTrue(self.page.locator("#feeding-state").is_hidden())
        self.assertEqual(self.page.locator("#credit").inner_text(),"3 sats credit")
        self.assertEqual(self.errors,[])


    def test_small_credits_update_progress_but_suppress_all_payment_effects(self):
        self.snapshot(credit=3)
        self.send({"type":"sats_received","source_type":"payment_received","seq":1,
            "amount_sats":9,"feed_credit_sats":12,"message":"Too small to announce", "goats":[{"name":"Dexter"}]})
        self.assertEqual(self.page.locator("#credit").inner_text(),"12 sats credit")
        self.assertFalse(self.page.locator("#sats-received-overlay").is_visible())
        self.assertFalse(self.page.locator("#lightning-img").is_visible())
        self.assertEqual(self.page.locator("#message").inner_text(),"")
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.send({"type":"event_skipped","source_type":"operator_credit_added","seq":2,"feed_credit_sats":21})
        self.assertEqual(self.page.locator("#credit").inner_text(),"21 sats credit")
        self.send({"type":"sats_received","source_type":"operator_credit_added","seq":3,
            "amount_sats":10,"feed_credit_sats":31,"message":"10 sats received!","goats":[{"name":"Dexter"}]})
        self.assertTrue(self.page.locator("#sats-received-overlay").is_visible())
        self.assertEqual(self.page.locator("#sats-received-overlay").inner_text(),"⚡ 10 sats ⚡")
        self.assertTrue(self.page.locator("#lightning-img").is_visible())
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.assertEqual(self.errors,[])

    def test_goat_portraits_follow_only_whole_names_in_scrolling_text(self):
        self.snapshot()
        self.send({"type":"sats_received","source_type":"payment_received","seq":1,
            "amount_sats":10,"feed_credit_sats":10,"message":"10 sats received!",
            "goats":[{"name":"Dexter"},{"name":"Nova"}]})
        self.page.clock.run_for(20)
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.send({"type":"interface_info","seq":2,"message":"Thanks, NOVA and Dexter!",
            "goats":[{"name":"Cosmo"}]})
        self.page.clock.run_for(1800)
        self.assertEqual(self.page.locator(".user-profile-name").all_inner_texts(),["Nova","Dexter"])
        self.assertEqual([urlsplit(src).path for src in self.page.locator(".accordion-content img").evaluate_all("nodes=>nodes.map(node=>node.src)")],
                         ["/images/nova.png","/images/dexter.png"])
        self.page.clock.run_for(13000)
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.send({"type":"interface_info","seq":3,"message":"A supernova, dexterity and Newtonian physics.",
            "goats":[{"name":"Nova"},{"name":"Dexter"},{"name":"Newton"}]})
        self.page.clock.run_for(20)
        self.assertEqual(self.page.locator(".accordion-item").count(),0)
        self.assertEqual(self.errors,[])


    def test_status_loss_hides_banner_without_resetting_queue_or_override(self):
        banner = self.page.locator("#feeding-state")
        self.snapshot(credit=2340)
        self.page.wait_for_function("document.querySelector('#feeding-state').dataset.state === 'paused'")
        self.assertTrue(banner.is_visible())
        self.page.route("**/api/v1/status", lambda route: route.fulfill(status=503, body="unavailable"))
        self.page.clock.run_for(11000)
        self.page.wait_for_function("document.querySelector('#feeding-state').dataset.state === 'unknown'")
        self.assertTrue(banner.is_hidden())
        self.assertEqual(banner.text_content(), "")
        self.assertFalse(banner.get_attribute("title"))
        self.assertEqual(self.page.locator("#credit").inner_text(), "2,340 sats credit")
        self.assertFalse(self.page.locator("#feeder-triggered").is_visible())
        self.page.unroute("**/api/v1/status")
        self.status_payload.update(mode="active", feeder_override_active=True)
        self.page.clock.run_for(11000)
        self.page.wait_for_function("document.querySelector('#feeding-state').dataset.state === 'paused'")
        self.assertTrue(banner.is_visible())
        self.assertIn("2 feedings queued", banner.inner_text())
        self.assertEqual(self.errors, [])

    def test_no_pause_banner_at_startup_without_status(self):
        self.page.route("**/api/v1/status", lambda route: route.abort())
        self.page.reload()
        self.page.wait_for_function("document.querySelector('#feeding-state').dataset.state === 'unknown'")
        banner = self.page.locator("#feeding-state")
        self.assertTrue(banner.is_hidden())
        self.status_payload.update(mode="active", feeder_override_active=False)
        self.page.unroute("**/api/v1/status")
        self.page.clock.run_for(11000)
        self.page.wait_for_function("document.querySelector('#feeding-state').dataset.state === 'ready'")
        self.assertTrue(banner.is_hidden())
        self.status_payload.update(mode="bad")
        self.page.clock.run_for(11000)
        self.page.wait_for_function("document.querySelector('#feeding-state').dataset.state === 'unknown'")
        self.assertTrue(banner.is_hidden())
        self.assertEqual(self.errors, [])

    def test_paused_banner_counts_queued_feedings_without_debit_or_false_feed(self):
        self.snapshot(credit=2340)
        self.page.clock.run_for(11000)
        self.assertIn("2 feedings queued to run when feeding resumes", self.page.locator("#feeding-queue").inner_text())
        self.assertIn("2 feedings queued",self.page.locator("#sats_left").inner_text())
        self.assertEqual(self.page.locator("#credit").inner_text(),"2,340 sats credit")
        self.assertFalse(self.page.locator("#feeder-triggered").is_visible())
        self.status_payload.update(mode="canary",feeder_override_active=False)
        self.page.clock.run_for(11000)
        self.assertTrue(self.page.locator("#feeding-state").is_hidden())
        self.assertEqual(self.page.locator("#credit").inner_text(),"2,340 sats credit")
        self.send({"type":"feeder_trigger","source_type":"feeder_confirmed","seq":1,"feed_credit_sats":1340,"message":"Confirmed"})
        self.status_payload["feeder_override_active"]=True
        self.page.clock.run_for(11000)
        self.assertIn("1 feeding queued to run when feeding resumes",self.page.locator("#feeding-queue").inner_text())
        self.assertEqual(self.page.locator("#credit").inner_text(),"1,340 sats credit")
        self.assertEqual(self.errors,[])

    def test_pending_confirmation_is_not_promised_as_another_queued_feeding(self):
        self.snapshot(credit=2340,unresolved_feed_attempt=STREAM)
        self.status_payload.update(unresolved_feed_attempt=STREAM)
        self.page.clock.run_for(11000)
        text=self.page.locator("#feeding-queue").inner_text()
        self.assertIn("1 feeding queued",text)
        self.assertIn("earlier feeding is awaiting confirmation",text)
        self.assertEqual(self.page.locator("#credit").inner_text(),"2,340 sats credit")
        self.assertFalse(self.page.locator("#feeder-triggered").is_visible())
        self.assertEqual(self.errors,[])
