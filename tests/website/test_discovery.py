import json
import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.robotparser import RobotFileParser

ROOT = Path(__file__).resolve().parents[2] / "web"
URL = "https://lightning-goats.com/"


class DiscoveryTests(unittest.TestCase):
    def test_canonical_discovery(self):
        robots = RobotFileParser()
        robots.parse((ROOT / "robots.txt").read_text().splitlines())
        self.assertEqual(robots.site_maps(), [URL + "sitemap.xml"])
        for agent in ("Googlebot", "bingbot", "OAI-SearchBot"):
            for path in (
                "",
                "sitemap.xml",
                "images/preview-image.png",
                "vendor/bootstrap.min.css",
            ):
                self.assertTrue(robots.can_fetch(agent, URL + path))
        urls = ET.parse(ROOT / "sitemap.xml").findall(
            ".//{http://www.sitemaps.org/schemas/sitemap/0.9}loc"
        )
        self.assertEqual([node.text for node in urls], [URL, URL + "agents/"])

    def test_static_publisher_and_page(self):
        html = (ROOT / "index.html").read_text()
        self.assertIn(f'<link rel="canonical" href="{URL}">', html)
        graph = json.loads(
            html.split('<script type="application/ld+json">')[1].split("</script>")[0]
        )["@graph"]
        nodes = {node["@type"]: node for node in graph}
        page, site, org = (nodes[key] for key in ("WebPage", "WebSite", "Organization"))
        self.assertEqual(page["isPartOf"]["@id"], site["@id"])
        self.assertEqual(site["publisher"]["@id"], org["@id"])
        self.assertEqual(page["url"], URL)
        self.assertIn(f"<title>{page['name']}</title>", html)
        self.assertIn(f'content="{page["description"]}"', html)
        static = re.sub(r"<script.*?</script>", "", html, flags=re.S)
        for anchor in ("watching", "feeding", "nostr"):
            self.assertIn(f'<details id="{anchor}">', static)
        self.assertIn("during daylight hours", static)
