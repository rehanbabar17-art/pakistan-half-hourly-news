from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import time
import unittest

os.environ["ACLED_TEST_MODE"] = "1"
os.environ.setdefault("ACLED_NTFY_TOPIC", "acled-test-topic")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fetch_acled_twitter as acled


class ACLEDModuleTests(unittest.TestCase):
    def test_default_topic_matches_requested_ntfy_channel(self):
        self.assertEqual(
            acled.DEFAULT_ACLED_NTFY_TOPIC, "IncidentUpdatesWarX7B9N2V4C8Z1M5"
        )

    def test_dedup_blocks_repeat_url_and_near_identical_repost(self):
        entry = {
            "title": "Two years after the fall of Bashar al-Assad, #Syria is seeing less violence - Google News",
            "summary": "ACLED records a 53% drop in violence from 2025 to 2026, while protests have increased by more than 56%.",
            "link": "https://news.google.com/rss/articles/CBMiSy",
        }
        seen = {"hash1": acled.build_seen_record(entry)}

        self.assertTrue(acled.is_duplicate_entry(entry, seen))

        repost = {
            "title": "Two years after the fall of Bashar al-Assad, Syria is seeing less violence",
            "summary": "ACLED records a 53% drop in violence from 2025 to 2026, while protests have increased by more than 56%.",
            "link": "https://x.com/ACLEDINFO/status/12345",
        }
        self.assertTrue(acled.is_duplicate_entry(repost, seen))

        different = {
            "title": "ACLED conflict update for Sudan: civilian fatalities rise in Khartoum",
            "summary": "New conflict data indicates rising casualties across Darfur and Khartoum.",
            "link": "https://x.com/ACLEDINFO/status/67890",
        }
        self.assertFalse(acled.is_duplicate_entry(different, seen))

    def test_recency_window_and_72h_pruning(self):
        now = datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)
        fresh = {"published_parsed": (2026, 12, 15, 4, 0, 0, 0, 0, 0)}
        stale = {"published_parsed": (2026, 12, 14, 20, 0, 0, 0, 0, 0)}
        self.assertTrue(acled.is_recent(fresh, now))
        self.assertFalse(acled.is_recent(stale, now))

        ts_now = int(time.time())
        pruned = acled._prune_seen(
            {
                "keep": {"ts": ts_now - 3600},
                "drop": {"ts": ts_now - 80 * 3600},
            }
        )
        self.assertIn("keep", pruned)
        self.assertNotIn("drop", pruned)

    def test_headline_and_message_formatting_require_link(self):
        entry = {
            "title": "Two years after the fall of Bashar al-Assad, #Syria is seeing less violence - Google News",
            "summary": "ACLED records a 53% drop in violence from 2025 to 2026.",
            "link": "https://x.com/ACLEDINFO/status/99999",
        }
        headline = acled.extract_headline(entry)
        self.assertIn("Syria", headline)
        self.assertNotIn("#", headline)

        msg = acled.format_message(entry)
        self.assertIn("Source: X/Twitter (@ACLEDINFO)", msg)
        self.assertIn("Published:", msg)
        self.assertIn("Link: https://x.com/ACLEDINFO/status/99999", msg)
        self.assertFalse(acled.send_to_ntfy(msg, headline, link=""))


if __name__ == "__main__":
    unittest.main()
