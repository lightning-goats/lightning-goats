"""Keep the two public onboarding examples in sync without making network writes."""

import html
import re
import unittest
from pathlib import Path


class IdentityGuide(unittest.TestCase):
    def test_released_example(self):
        web = Path(__file__).resolve().parents[2] / "web"
        guide = (web / "agents/index.html").read_text()
        machine = (web / "llms.txt").read_text()
        example = guide.split('id="keymaster-example"', 1)[1].split("<code>", 1)[1]
        code = html.unescape(example.split("</code>", 1)[0])
        self.assertEqual(
            code, machine.split("```typescript\n", 1)[1].split("\n```", 1)[0]
        )
        for marker in (
            "verifyEvent(event)",
            "['bot','true']",
            "['archon',did]",
            "['client','Lightning Goats Agent']",
            "confirmed === true",
        ):
            self.assertIn(marker, code)
        for text in (guide, machine):
            for ref in (
                "pull/2341",
                "pull/2342",
                "get_agent_events",
                "lud16",
                "get_interaction_result",
                "get_cyberherd_rewards",
            ):
                self.assertIn(ref, text)
            self.assertEqual(
                re.findall(r"npm install [^\n<]+", text),
                re.findall(r"npm install [^\n<]+", machine),
            )
        self.assertNotIn("exportNsec", code)
        self.assertNotIn("console.log(await", code)
