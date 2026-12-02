import unittest

from landosaur_intake.benchmark import source_keys
from landosaur_intake.county import parse_hoke_surplus, StructureError
from landosaur_intake.fetch import FetchError, Robots
from landosaur_intake.runner import SOURCES, check_source_url
from urllib.parse import urlsplit


class IntakeTests(unittest.TestCase):
    def test_robots_precedence_and_pacing(self):
        rules = Robots("""User-agent: *
Disallow: /
User-agent: landosaur-land-marketplace
Disallow: /archive/
Allow: /archive/public/
Crawl-delay: 2
""")
        self.assertFalse(rules.allows(urlsplit("https://example.org/archive/other")))
        self.assertTrue(rules.allows(urlsplit("https://example.org/archive/public/")))
        self.assertEqual(rules.delay, 2)

    def test_unreviewed_redirect_origin_is_rejected(self):
        check_source_url(SOURCES["muskegon"], "https://maps.muskegoncountygis.com/landbank_deeds/")
        with self.assertRaises(FetchError):
            check_source_url(SOURCES["muskegon"], "https://maps.muskegoncountygis.com.example.org/")

    def test_changed_county_schema_fails_closed(self):
        with self.assertRaises(StructureError):
            parse_hoke_surplus("<main>County catalog unavailable</main>", None, print)

    def test_replay_source_selection(self):
        self.assertEqual(source_keys("hoke,athens"), ["hoke", "athens"])
