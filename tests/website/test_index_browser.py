"""Actual index UI with isolated wallets/relays; no payment or publication.

Zap fixtures use the shipped native Schnorr implementation for both signatures.
Their BOLT11 strings exercise the receipt display parser, not invoice settlement.
"""
import io
import json
import mimetypes
import os
from pathlib import Path
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from PIL import Image
import zxingcpp

ROOT = Path(__file__).resolve().parents[2] / "web"
ORIGIN = "https://lightning-goats.com"
LG = "669ebbcccf409ee0467a33660ae88fd17e5379e646e41d7c236ff4963f3c36b6"
INVOICE = "lnbc10u1" + "q" * 120
CASHU_REQUEST = json.loads((Path(__file__).parent / "fixtures/cashu-requests.json").read_text())["requests"]["creqA"]
POOL = """
window.mockSubscriptions = [];
class FixturePool {
  subscribe(relays, filter, callbacks) {
    const item = {relays, filter, callbacks, closed:false};
    mockSubscriptions.push(item);
    return {close() {item.closed = true;}};
  }
  querySync(relays, filter) {return Promise.resolve((window.fixtureProfiles || []).filter(e=>filter.authors?.includes(e.pubkey)));}
  get(relays, filter) {return Promise.resolve(window.fixtureEvents?.find(e=>filter.ids?.includes(e.id)) || null);}
  publish() {window.publications = (window.publications || 0)+1; return [Promise.resolve()];}
  close() {}
}
"""
MOCK = POOL + """
window.NostrTools = {SimplePool:FixturePool, verifyEvent:e=>e.mockVerified === true,
  nip19:{npubEncode:key=>'npub-test-'+key}, nip57:{}};
"""
NATIVE = (ROOT / "vendor/nostr.bundle.js").read_text() + POOL + """
window.NativeNostrTools = NostrTools;
window.fixtureIssuerKey = NostrTools.generateSecretKey();
window.fixtureIssuer = NostrTools.getPublicKey(fixtureIssuerKey);
window.fixtureSenderKey = NostrTools.generateSecretKey();
window.fixtureSender = NostrTools.getPublicKey(fixtureSenderKey);
window.NostrTools = {...NostrTools, SimplePool:FixturePool, verifyEvent:e=>
  ([30311,9041].includes(e.kind) && e.mockVerified === true) || NativeNostrTools.verifyEvent(e)};
window.fixtureProfiles = [NostrTools.finalizeEvent({kind:0, created_at:Math.floor(Date.now()/1000),
  tags:[], content:JSON.stringify({display_name:'Sat',picture:'javascript:alert(1)'})},fixtureSenderKey)];
window.makeReceipt = (changes={}) => {
  const now = Math.floor(Date.now()/1000);
  const tags = [['p','669ebbcccf409ee0467a33660ae88fd17e5379e646e41d7c236ff4963f3c36b6'],
    ['amount','21000'],['relays','wss://relay.damus.io'],['e','e'.repeat(64)]];
  const template = {kind:9734,created_at:now,content:'<img src=x onerror=alert(1)>',tags,...changes.request};
  const request = NostrTools.finalizeEvent(template, fixtureSenderKey);
  const receipt = {kind:9735,created_at:now,content:'',tags:[
    ['p',tags[0][1]],['P',fixtureSender],['e','e'.repeat(64)],
    ['description',JSON.stringify(request)],['bolt11','lnbc210n1'+'q'.repeat(120)]],...changes.receipt};
  return NostrTools.finalizeEvent(receipt, changes.wrongIssuer ? fixtureSenderKey : fixtureIssuerKey);
};
"""


class IndexBrowserTests(unittest.TestCase):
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
        self.context = self.browser.new_context(service_workers="block")
        self.addCleanup(self.context.close)
        self.context.route("**/*", self.route)
        self.context.route_web_socket("**/*", lambda socket: socket.close())
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.invoices = []
        self.native = False
        self.cashu = {**CASHU_REQUEST, "enabled": True}
        self.cashu_requests = []

    def route(self, route):
        url = urlsplit(route.request.url)
        if url.netloc != "lightning-goats.com":
            route.fulfill(body="")
            return
        path = url.path
        if path == "/site-config.js":
            route.fulfill(content_type="text/javascript", body="window.LightningGoatsSite={paymentsEnabled:true,cyberherdEnabled:true}")
        elif path == "/vendor/nostr.bundle.js":
            route.fulfill(content_type="text/javascript", body=NATIVE if self.native else MOCK)
        elif path == "/vendor/nostr-login.js":
            route.fulfill(content_type="text/javascript", body="")
        elif path in {"/.well-known/lnurlp/" + goat for goat in ("cosmo", "dexter", "newton", "nova", "rowan")}:
            route.fulfill(json={"tag": "payRequest", "minSendable": 1000, "maxSendable": 1000000000,
                                "callback": ORIGIN + "/lnurlp/" + path.split("/")[-1] + "/callback"})
        elif path == "/.well-known/lnurlp/herd":
            issuer = self.page.evaluate("window.fixtureIssuer || 'a'.repeat(64)")
            route.fulfill(content_type="application/json", body=json.dumps({
                "tag": "payRequest", "callback": ORIGIN + "/lnurlp/herd/callback",
                "minSendable": 1000, "maxSendable": 1000000000,
                "allowsNostr": True, "nostrPubkey": issuer}))
        elif path.startswith("/lnurlp/") and path.endswith("/callback"):
            self.invoices.append(route.request.url)
            route.fulfill(content_type="application/json", body=json.dumps({"pr": INVOICE}))
        elif path == "/api/v1/status":
            route.fulfill(json={"threshold_sats": 1000, "feed_credit_sats": 760})
        elif path == "/api/v1/feeding/checkout":
            creq = json.loads((Path(__file__).parent / "fixtures/cashu-requests.json").read_text())["requests"]["creqB"]["request"]
            route.fulfill(json={"state": "ready", "amount_sats": 240, "invoice": INVOICE, "cashu": creq,
                                "uri": f"bitcoin:?lightning={INVOICE}&creq={creq}"})
        elif path == "/api/v1/cyberherd":
            route.fulfill(status=503, content_type="application/json", body="{}")
        elif path == "/api/v1/cashu/request":
            self.cashu_requests.append((route.request.method, url.query))
            if self.cashu is None:
                route.fulfill(status=503, content_type="application/json", body="{}")
            else:
                route.fulfill(content_type="application/json", body=json.dumps(self.cashu))
        else:
            file = ROOT / ("index.html" if path == "/" else path.lstrip("/"))
            if file.is_file() and file.resolve().is_relative_to(ROOT):
                route.fulfill(content_type=mimetypes.guess_type(file)[0] or "text/plain", body=file.read_bytes())
            else:
                route.fulfill(body="")

    def open(self):
        self.page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=120000)

    def pay(self):
        self.page.locator("#zapCreateButton").click()
        self.page.wait_for_function("!document.getElementById('zapCreateButton').disabled")

    def test_open_page_receives_score_changes_and_flags_stale_data(self):
        self.context.add_init_script("""
            window.EventSource = class {
                constructor(url) { if (url === "/goat-scores.events") window.board = this; }
                close() {}
            };
        """)
        self.open()
        self.page.wait_for_selector("#scoreInfo:visible")
        target = self.page.locator('.goats figure:has(img[src="/images/nova.png"]) .goat-score')
        for amount, stale in ((1, False), (1, True), (2, False)):
            self.page.evaluate("state => board.onmessage({data:JSON.stringify(state)})",
                               {"totals": dict(cosmo=0, dexter=21, nova=amount, newton=0, rowan=0), "stale": stale})
            self.assertEqual(target.inner_text(), "1 sat" if amount == 1 else "2 sats")
            self.assertEqual("last available" in self.page.locator("#scoreInfo").inner_text(), stale)
        self.assertFalse(self.invoices or self.errors)

    def test_portraits_and_scores_use_the_correct_goats(self):
        totals = dict(rowan=19, newton=45, dexter=70, cosmo=91, nova=0)
        self.page.route("**/goat-scores.json", lambda r: r.fulfill(json=totals))
        self.open()
        self.page.wait_for_selector("#scoreInfo:visible")
        self.assertIn("total sats received", self.page.locator("#scoreInfo").inner_text())
        for goat, amount in totals.items():
            figure = self.page.locator(f'.goats figure:has(img[src="/images/{goat}.png"])')
            self.assertEqual(figure.locator(".goat-score").inner_text(), f"{amount} sats")
            photo = figure.locator("span")
            box = photo.bounding_box()
            self.assertGreater(box["width"], box["height"])
            self.assertEqual(photo.evaluate("el => getComputedStyle(el).borderRadius"), "14px")
        self.assertFalse(self.invoices or self.cashu_requests or self.errors)

    def test_goat_webln_routes_every_address_and_requires_explicit_payment(self):
        self.open()
        self.page.evaluate("""() => {
            window.calls = [];
            window.webln = {async enable(){calls.push("enable")},
                async sendPayment(invoice){calls.push(invoice);return {preimage:"fixture"}}};
        }""")
        for n, goat in enumerate(("cosmo", "dexter", "newton", "nova", "rowan")):
            link = self.page.locator(f'.goat-address:has-text("{goat}@")')
            link.scroll_into_view_if_needed()
            link.locator("img").evaluate("img => img.decode()")
            (link.locator("img") if n % 2 else link.locator("bdi")).click()
            self.assertEqual(self.page.locator("#goatPayAddress").inner_text(), goat + "@lightning-goats.com")
            self.assertEqual(self.page.locator("#goatPay a").get_attribute("href"), link.get_attribute("href"))
            self.assertEqual(len(self.invoices), n)
            self.assertEqual(self.page.evaluate("calls"), ["enable", INVOICE] * n)
            self.page.locator("#goatPayAmount").fill("1")
            self.page.locator("#goatPay [type=submit]").click()
            self.page.get_by_text("Wallet reports payment sent.", exact=False).wait_for()
            self.assertEqual(self.invoices[-1], ORIGIN + "/lnurlp/" + goat + "/callback?amount=1000")
            self.assertEqual(self.page.evaluate("calls"), ["enable", INVOICE] * (n + 1))
            self.assertTrue(self.page.locator("#goatPay [type=submit]").is_disabled())
            self.page.keyboard.press("Escape")
        self.assertFalse(self.errors)

    def test_goat_without_webln_leaves_wallet_link_to_browser(self):
        self.open()
        untouched = self.page.locator(".goat-address").first.evaluate("""link => {
            let fallback;
            document.addEventListener("click", e => {
                fallback = !e.defaultPrevented && link.href.startsWith("lightning:LNURL1");
                e.preventDefault();
            }, {once:true});
            link.click();
            return fallback;
        }""")
        self.assertTrue(untouched)
        self.assertFalse(self.page.locator("#goatPay").is_visible())
        self.assertFalse(self.invoices or self.errors)

    def test_goat_alby_refusal_and_uncertain_retry(self):
        self.open()
        self.page.evaluate("""() => {
            window.alby = {webln:{async enable(){throw Error("refused")},
                async sendPayment(){throw Error("unknown")}}};
        }""")
        self.page.locator('.goat-address:has-text("nova@")').click()
        self.page.locator("#goatPayAmount").fill("37")
        pay = self.page.locator("#goatPay [type=submit]")
        pay.click()
        self.page.get_by_text("Payment could not start.", exact=False).wait_for()
        self.assertEqual(self.invoices, [])
        self.page.evaluate("() => {alby.webln.enable = async () => {}}")
        pay.click()
        self.page.get_by_text("Retry same invoice").wait_for()
        self.assertEqual(self.page.locator("#goatPay a").get_attribute("href"), "lightning:" + INVOICE)
        self.page.evaluate("() => {alby.webln.sendPayment = async () => ({preimage:'fixture'})}")
        pay.click()
        self.page.get_by_text("Wallet reports payment sent.", exact=False).wait_for()
        self.assertEqual(self.invoices, [ORIGIN + "/lnurlp/nova/callback?amount=37000"])
        self.assertFalse(self.errors)

    def test_goat_lightning_codes_match_portraits_and_wallet_links(self):
        self.open()
        goats = ("cosmo", "dexter", "newton", "nova", "rowan")
        self.assertEqual(self.page.locator(".goat-address").count(), len(goats))
        for width in (320, 768, 1440):
            self.page.set_viewport_size({"width": width, "height": 850})
            self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)
            for goat in goats:
                figure = self.page.locator(f'.goats figure:has(img[src="/images/{goat}.png"])')
                link = figure.locator("a.goat-address")
                self.assertEqual(link.text_content(), goat + "@lightning-goats.com")
                code = link.locator("img")
                code.scroll_into_view_if_needed()
                code.evaluate("img => img.decode()")
                scan = zxingcpp.read_barcode(Image.open(io.BytesIO(code.screenshot())))
                self.assertIsNotNone(scan, (width, goat))
                self.assertEqual(link.get_attribute("href"), "lightning:" + scan.text)
                self.assertTrue(scan.text.startswith("LNURL1"))
                alphabet = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
                bits = "".join(f"{alphabet.index(c):05b}" for c in scan.text[6:-6].lower())
                url = bytes(int(bits[n:n+8], 2) for n in range(0, len(bits)-7, 8)).decode()
                self.assertEqual(url, ORIGIN + "/.well-known/lnurlp/" + goat)
        self.assertFalse(self.invoices or self.cashu_requests or self.errors)

    def test_responsive_viewer_and_preset_selection_never_pays(self):
        self.open()
        self.page.wait_for_function("document.getElementById('feedLightningAmount').value === '240'")
        for width in (1440,1024,881,768,390,360,320):
            self.page.set_viewport_size({"width":width,"height":844})
            self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"),width)
            self.assertGreaterEqual(self.page.locator("#goatCam").bounding_box()["height"],200)
        self.page.locator("#toggleChat").click()
        self.assertTrue(self.page.locator("#chatPane").is_hidden())
        self.page.locator("#toggleChat").click()
        self.assertTrue(self.page.locator("#chatPane").is_visible())
        for key,amount in (("500","500"),("auto","240")):
            self.page.locator(f'[data-sats="{key}"]').click()
            self.assertEqual(self.page.locator("#feedLightningAmount").input_value(),amount)
        self.assertFalse(self.invoices or self.cashu_requests or self.errors)

    def test_viewer_reflows_without_replacing_player_or_losing_input(self):
        self.open()
        page = self.page
        page.wait_for_function("document.getElementById('feedLightningAmount').value === '240'")
        page.set_viewport_size({"width":390, "height":844})
        page.locator("#toggleChat").click()
        page.locator("#feedLightningAmount").fill("789")
        page.evaluate("window.originalPlayer = document.querySelector('#goatCam').contentWindow")
        widths = {}
        for width, height in [(844,390),(915,412),(1024,768),(1280,720),(1920,1080),
                              (3840,2160),(768,1024),(390,844)]:
            page.set_viewport_size({"width":width, "height":height})
            page.wait_for_function("wide => document.querySelector('#chatPane').hidden !== wide",
                                   arg=width > 880, timeout=3000)
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
            player = page.locator("#goatCam").bounding_box()
            widths[width] = player["width"]
            self.assertLessEqual(player["height"], height + 1)
            self.assertAlmostEqual(player["height"], player["width"] * 9/16, delta=1)
            if width > 880:
                chat = page.locator("#chatPane").bounding_box()
                self.assertGreaterEqual(chat["x"], player["x"] + player["width"])
            self.assertTrue(page.evaluate("originalPlayer === document.querySelector('#goatCam').contentWindow"))
            self.assertEqual(page.locator("#feedLightningAmount").input_value(), "789")
        self.assertGreater(widths[3840], 1.6 * widths[1920])
        self.assertFalse(self.invoices or self.cashu_requests or self.errors)

    def test_signed_room_goal_supplies_watch_link_and_retry(self):
        self.open()
        self.page.evaluate("""lg=>{
          const id='e'.repeat(64);
          window.fixtureEvents=[{mockVerified:true,kind:9041,id,pubkey:lg,
            tags:[['amount','10000000'],['r','https://youtu.be/abc_DEF-123']],content:''}];
          mockSubscriptions.find(s=>s.filter.kinds[0]===30311).callbacks.onevent({mockVerified:true,
            kind:30311,id:'c'.repeat(64),pubkey:lg,created_at:Math.floor(Date.now()/1000),
            tags:[['d','fixture'],['status','live'],['goal',id]],content:''});
        }""", LG)
        self.page.wait_for_function("document.getElementById('watchLink').href.endsWith('abc_DEF-123')",timeout=3500)
        self.page.locator("#retryVideo").click()
        frame=self.page.locator("#goatCam").get_attribute("src")
        self.assertIn("/embed/abc_DEF-123?",frame)
        self.assertIn("autoplay=0",frame)
        self.assertFalse(self.errors)

    def test_visible_button_opens_one_action_webln_and_reuses_uncertain_invoice(self):
        self.context.add_init_script("""
          window.walletCalls=[]; window.failPayment=true;
          window.alby={webln:{async enable(){walletCalls.push('enable');},async sendPayment(invoice){
            walletCalls.push(invoice); if(failPayment) throw Error('cancelled'); return {preimage:'fixture'};
          }}};
        """)
        self.open()
        hotspot = self.page.locator("#feedLightningButton")
        self.assertIsNone(hotspot.get_attribute("href"))
        self.page.evaluate("""window.feedClicks = 0; document.getElementById('feedLightningButton')
            .addEventListener('click', () => window.feedClicks++)""")
        hotspot.click()
        self.assertEqual(self.page.evaluate("window.feedClicks"), 1)
        self.page.locator("#finishLightning").click()
        self.page.get_by_text("Check your wallet before retrying this invoice.").wait_for()
        self.assertEqual(self.page.evaluate("walletCalls"), ["enable", INVOICE])
        self.page.evaluate("window.failPayment=false")
        self.page.locator("#finishLightning").click()
        self.page.get_by_text("Wallet reports payment sent.", exact=False).wait_for()
        self.assertEqual(self.page.evaluate("walletCalls"), ["enable", INVOICE, "enable", INVOICE])
        self.assertEqual(self.invoices, [])
        self.assertEqual(self.page.evaluate("window.publications || 0"), 0)
        self.assertEqual(self.errors, [])

    def test_permission_refusal_has_no_invoice_then_external_wallet_fallback(self):
        self.context.add_init_script("window.webln={async enable(){throw Error('refused')},async sendPayment(){throw Error('must not run')}}")
        self.open()
        self.page.locator("#feedLightningAmount").fill("37")
        self.page.locator("#feedLightningButton").click()
        self.page.get_by_text("Payment could not be started.", exact=False).wait_for()
        self.assertEqual(self.invoices, [])
        self.page.evaluate("delete window.webln")
        self.page.locator("#feedLightningButton").click()
        self.page.locator("#zapQr").wait_for(state="visible")
        self.assertEqual(len(self.invoices), 1)
        self.assertEqual(urlsplit(self.invoices[0]).query, "amount=37000")
        self.assertEqual(self.page.locator("#zapWalletButton").get_attribute("href"), "lightning:" + INVOICE)
        self.assertEqual(self.errors, [])

    def test_cashu_below_player_and_opens_case_sensitive_request(self):
        self.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=ORIGIN)
        self.page.set_viewport_size({"width": 1440, "height": 900})
        self.open()
        video = self.page.locator("#video-container").bounding_box()
        cashu = self.page.get_by_role("button", name="Pay with Cashu", exact=True)
        self.assertTrue(cashu.is_visible())
        lower = cashu.bounding_box()
        upper = self.page.locator("#feedLightningButton").bounding_box()
        for control in (upper,lower):
            self.assertGreaterEqual(control["y"],video["y"]+video["height"])
        self.assertEqual(self.page.locator("#video-container button").count(),0)
        self.assertEqual(self.cashu_requests, [])
        cashu.click()
        self.page.locator("#cashuCopyButton").wait_for(state="visible")
        qr = zxingcpp.read_barcode(Image.open(io.BytesIO(self.page.locator("#cashuQr").screenshot())))
        self.assertIsNotNone(qr)
        self.assertEqual(qr.text, CASHU_REQUEST["request"])
        self.page.locator("#cashuCopyButton").click()
        self.page.get_by_text("Payment request copied.", exact=True).wait_for()
        self.assertEqual(self.page.evaluate("navigator.clipboard.readText()"), CASHU_REQUEST["request"])
        self.assertEqual(self.cashu_requests, [("GET", "")])
        self.assertEqual(self.invoices, [])
        self.assertEqual(self.errors, [])

    def test_finish_feeding_scannable_qr_links_and_retry_identity(self):
        self.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=ORIGIN)
        descriptor = json.loads((Path(__file__).parent / "fixtures/cashu-requests.json").read_text())
        creq = descriptor["requests"]["creqB"]["request"]
        uri = f"bitcoin:?lightning={INVOICE}&creq={creq}"
        calls = []

        def checkout(route):
            self.assertEqual(route.request.method, "POST")
            calls.append(route.request.post_data_json)
            if len(calls) == 1:
                route.fulfill(status=503, body="")
            elif len(calls) == 2:
                route.fulfill(json={"state":"ready","amount_sats":240,"invoice":INVOICE,"cashu":creq,"uri":uri})
            else:
                route.fulfill(json={"state":"funded","credit_sats":1000,"threshold_sats":1000})

        self.page.route("**/api/v1/feeding/checkout", checkout)
        self.open()
        self.page.wait_for_function("document.getElementById('feedLightningAmount').value === '240'")
        self.page.locator("#feedPanel").get_by_role("button", name="Feed the Goats", exact=True).click()
        self.page.locator("#finishRetry").click()
        image = self.page.locator("#finishQr")
        image.wait_for(state="visible")
        decoded = zxingcpp.read_barcode(Image.open(io.BytesIO(image.screenshot())))
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.text, uri)
        for name, target in [("finishWallet",uri), ("finishLightning","lightning:"+INVOICE),
                             ("finishCashu","bitcoin:?creq="+creq)]:
            self.assertEqual(self.page.locator("#"+name).get_attribute("href"),target)
        for name, text in [("copyFinishLightning", INVOICE), ("copyFinishCashu", creq)]:
            self.page.locator("#"+name).click()
            self.page.wait_for_function("async expected => (await navigator.clipboard.readText()) === expected", arg=text)
        self.assertEqual(calls[0], calls[1])
        self.page.locator("#finishGoat").select_option("dexter")
        self.page.get_by_text("This feeding is already funded.").wait_for()
        self.assertTrue(image.is_hidden())
        self.assertEqual(calls[2]["user"], "dexter")
        self.assertNotEqual(calls[1]["id"], calls[2]["id"])
        self.assertEqual(self.errors, [])

    def test_paste_cashu_uses_body_only_and_follows_private_status(self):
        self.cashu["mints"] = ["https://mint.example", "https://foreign.example"]
        calls = []
        def accept(route):
            calls.append((route.request.method, route.request.url, route.request.post_data_json))
            route.fulfill(status=202, json={"status": "pending", "capability": "a" * 64})
        def status(route):
            calls.append((route.request.method, route.request.url, route.request.post_data_json))
            route.fulfill(json={"status": "credited"})
        self.page.route("**/api/v1/cashu", accept)
        self.page.route("**/api/v1/cashu/status", status)
        self.open()
        self.page.locator("#feedCashuButton").click()
        self.page.get_by_text("Paste Cashu token", exact=True).click()
        self.assertIn("https://foreign.example", self.page.locator("#cashuMints").inner_text())
        self.page.locator("#cashuTender").fill("cashuBfixture")
        self.page.locator("#cashuSendToken").click()
        self.page.get_by_text("Payment credited to the feeder.", exact=True).wait_for()
        self.assertEqual(self.page.locator("#cashuTender").input_value(), "")
        self.assertEqual(calls, [("POST", ORIGIN + "/api/v1/cashu", "cashuBfixture"),
                                 ("POST", ORIGIN + "/api/v1/cashu/status", {"capability": "a" * 64})])
        self.assertEqual(self.errors, [])

    def test_mobile_feed_card_handles_cashu_outage_and_preserves_lightning(self):
        self.cashu = None
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.open()
        self.page.locator("#feedPanel").wait_for(state="visible")
        self.assertEqual(self.page.locator("#feedPanel progress, #feedPanel [role=progressbar]").count(), 0)
        self.page.get_by_text("240 sats remaining", exact=True).wait_for()
        panel = self.page.locator("#feedPanel").bounding_box()
        chat = self.page.locator(".chat-panel").bounding_box()
        self.assertLess(panel["y"] + panel["height"], chat["y"])
        self.assertEqual(self.page.get_by_role("link", name="Send a Nutzap on Nostr").count(), 0)
        self.page.locator("#feedCashuButton").click()
        self.page.get_by_text("Cashu is temporarily unavailable. You can still pay with Lightning.", exact=True).wait_for()
        self.assertTrue(self.page.locator("#cashuRequestWrap").is_hidden())
        self.cashu = {**CASHU_REQUEST, "enabled": True}
        self.page.locator("#cashuRetryButton").click()
        self.page.locator("#cashuCopyButton").wait_for(state="visible")
        self.assertEqual(self.page.locator("#cashuRequest").input_value(), CASHU_REQUEST["request"])
        self.page.locator("#cashuModal").get_by_role("button", name="Close").click()
        self.page.locator("#cashuModal").wait_for(state="hidden")
        self.page.locator("#feedLightningAmount").fill("37")
        self.page.locator("#feedLightningButton").click()
        self.page.locator("#zapModal").wait_for(state="visible")
        self.assertEqual(self.page.locator("#zapAmount").input_value(), "37")
        self.assertEqual(self.page.locator("#zapWalletButton").get_attribute("href"), "lightning:" + INVOICE)
        self.assertTrue(self.page.locator("#zapQr").is_visible())
        self.assertEqual(len(self.invoices), 1)
        self.assertEqual(urlsplit(self.invoices[0]).query, "amount=37000")
        self.assertEqual(self.page.locator(".lg-title").count(), 0)
        self.assertEqual(self.errors, [])

    def test_feed_button_asks_alby_to_pay_the_visible_amount_in_one_click(self):
        self.context.add_init_script("""
            window.walletCalls = [];
            window.refusePermission = true;
            window.refusePayment = true;
            window.alby = {webln: {
                async enable() {
                    walletCalls.push("enable");
                    if (refusePermission) throw Error("permission cancelled");
                },
                async sendPayment(invoice) {
                    walletCalls.push(invoice);
                    if (refusePayment) throw Error("payment cancelled");
                    return {preimage: "fixture"};
                }
            }};
        """)
        self.open()
        amount = self.page.locator("#feedLightningAmount")
        amount.fill("1000001")
        self.page.locator("#feedLightningButton").click()
        self.assertTrue(amount.evaluate("input => input.validity.rangeOverflow"))
        self.assertEqual(self.page.evaluate("walletCalls"), [])
        amount.fill("1000000")
        self.assertTrue(amount.evaluate("input => input.checkValidity()"))
        amount.fill("42")
        button = self.page.locator("#feedLightningButton")
        button.click()
        self.page.get_by_text("Payment could not be started. No automatic retry was made.", exact=True).wait_for()
        self.assertEqual(self.invoices, [])
        self.page.evaluate("window.refusePermission = false")
        button.click()
        self.page.get_by_text("Wallet payment was cancelled", exact=False).wait_for()
        self.assertEqual(len(self.invoices), 1)
        self.assertEqual(urlsplit(self.invoices[0]).query, "amount=42000")
        self.assertTrue(self.page.locator("#zapModal").is_hidden())
        self.page.evaluate("window.refusePayment = false")
        button.click()
        self.page.get_by_text("Waiting for confirmation…", exact=False).wait_for()
        self.assertEqual(len(self.invoices), 1)
        self.assertEqual(self.page.evaluate("walletCalls"), ["enable", "enable", INVOICE, "enable", INVOICE])
        self.assertTrue(self.page.locator("#zapModal").is_hidden())
        self.assertEqual(self.errors, [])

    def test_real_signed_herd_zaps_are_safe_deduplicated_and_forgery_refused(self):
        self.native = True
        self.open()
        self.page.evaluate("""lg=>{
          const callback=mockSubscriptions.find(s=>s.filter.kinds[0]===30311).callbacks.onevent;
          // A foreign author merely tagging the project cannot select the room.
          callback({mockVerified:true,kind:30311,id:'b'.repeat(64),pubkey:'a'.repeat(64),
            created_at:Math.floor(Date.now()/1000),tags:[['d','fake'],['status','live'],['p',lg,'','host']],content:''});
        }""", LG)
        self.assertEqual(self.page.locator("#chatStatusDot.live").count(), 0)
        self.page.evaluate("""lg=>{
          mockSubscriptions.find(s=>s.filter.kinds[0]===30311).callbacks.onevent({mockVerified:true,
            kind:30311,id:'c'.repeat(64),pubkey:lg,created_at:Math.floor(Date.now()/1000),
            tags:[['d','fixture'],['status','live']],content:''});
        }""", LG)
        self.page.wait_for_function("mockSubscriptions.some(s=>s.filter.kinds[0]===9735 && s.filter['#p'])")
        self.page.evaluate("""() => {
          window.deliver = event=>mockSubscriptions.find(s=>s.filter.kinds[0]===9735 && s.filter['#p']).callbacks.onevent(event);
          window.goodReceipt=makeReceipt(); deliver(goodReceipt); deliver(goodReceipt);
          const {id,sig,...replay}=goodReceipt;
          deliver(NativeNostrTools.finalizeEvent({...replay,created_at:replay.created_at+1},fixtureIssuerKey));
          deliver(makeReceipt({wrongIssuer:true}));
          deliver(makeReceipt({request:{kind:1}}));
          deliver(makeReceipt({request:{tags:[['p','a'.repeat(64)],['amount','21000'],['relays','wss://relay.damus.io']]}}));
          deliver(makeReceipt({request:{tags:[['p',goodReceipt.tags[0][1]],['amount','22000'],['relays','wss://relay.damus.io']]}}));
          deliver(makeReceipt({receipt:{created_at:Math.floor(Date.now()/1000)+301}}));
          deliver(makeReceipt({receipt:{tags:goodReceipt.tags.concat([['p',goodReceipt.tags[0][1]]])}}));
          const changed = JSON.parse(JSON.stringify(goodReceipt)); changed.content='forged'; deliver(changed);
        }""")
        self.page.wait_for_function("document.querySelector('.zap-line .chat-author')?.textContent==='Sat'")
        self.assertEqual(self.page.locator(".zap-message").count(), 1)
        self.assertEqual(self.page.locator(".zap-action").inner_text(), "has zapped")
        self.assertEqual(self.page.locator(".zap-amount").inner_text(), "21 sats.")
        self.assertIn("<img src=x", self.page.locator(".zap-comment").inner_text())
        self.assertEqual(self.page.locator(".zap-comment img").count(), 0)
        self.assertEqual(self.page.locator(".chat-avatar img").count(), 0)
        self.assertEqual(self.invoices, [])
        self.assertEqual(self.page.evaluate("window.publications || 0"), 0)
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
