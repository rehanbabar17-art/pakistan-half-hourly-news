from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import time
import unittest

os.environ["TELEGRAM_TEST_MODE"] = "1"
os.environ.setdefault("TELEGRAM_NTFY_TOPIC", "telegram-test-topic")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fetch_telegram_war_noir as tg


SAMPLE_HTML = """
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="war_noir/26018">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_text js-message_text" dir="auto">
        <a href="?q=%23Pakistan">#Pakistan</a> <i class="emoji"><b>🇵🇰</b></i>: Tehrik-e <a href="?q=%23Taliban">#Taliban</a> Pakistan (<a href="?q=%23TTP">#TTP</a>) carried out multiple attacks against Pakistani Forces.<br/><br/>Militants used IEDs and M4A1 carbines.<br/><br/><a href="https://x.com/war_noir/status/2132484014174822764">https://x.com/war_noir/status/2132484014174822764</a>
      </div>
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/war_noir/26018">
          <time datetime="2026-12-14T14:37:16+00:00">14:37</time>
        </a>
      </div>
    </div>
  </div>
</div>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message js-widget_message" data-post="war_noir/26019">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/war_noir/26019">
          <time datetime="2026-12-14T15:10:00+00:00">15:10</time>
        </a>
      </div>
    </div>
  </div>
</div>
"""


class TelegramWarNoirTests(unittest.TestCase):
    def test_default_topic_matches_requested_ntfy_channel(self):
        self.assertEqual(
            tg.DEFAULT_TELEGRAM_NTFY_TOPIC, "IncidentUpdatesWarX7B9N2V4C8Z1M5"
        )

    def test_parses_telegram_html_and_skips_captionless_media(self):
        posts = tg.parse_telegram_channel_html(SAMPLE_HTML, channel="war_noir")
        self.assertEqual(len(posts), 1)
        post = posts[0]
        self.assertEqual(post["post_id"], "war_noir/26018")
        self.assertEqual(post["url"], "https://t.me/war_noir/26018")
        self.assertEqual(
            post["external_url"],
            "https://x.com/war_noir/status/2132484014174822764",
        )
        self.assertIn("#Pakistan", post["text"])
        self.assertIn("(#TTP)", post["text"])
        self.assertNotIn("https://x.com/war_noir/status/2132484014174822764", post["text"])
        self.assertIsNotNone(post["published_dt"])

    def test_dedup_blocks_repeat_post_id_url_and_near_identical_repost(self):
        posts = tg.parse_telegram_channel_html(SAMPLE_HTML, channel="war_noir")
        post = posts[0]
        seen = {post["post_id"]: tg.build_seen_record(post)}

        self.assertTrue(tg.is_duplicate_post(post, seen))

        repost = {
            "post_id": "war_noir/26099",
            "url": "https://t.me/war_noir/26099",
            "external_url": "",
            "text": post["text"],
        }
        self.assertTrue(tg.is_duplicate_post(repost, seen))

        different = {
            "post_id": "war_noir/26100",
            "url": "https://t.me/war_noir/26100",
            "external_url": "",
            "text": "#Nigeria : ISWAP raided a military outpost in Borno State using heavy machine guns.",
        }
        self.assertFalse(tg.is_duplicate_post(different, seen))

    def test_recency_window_and_72h_pruning(self):
        now = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)
        fresh = {"published_dt": now - timedelta(hours=2)}
        stale = {"published_dt": now - timedelta(hours=8)}
        self.assertTrue(tg.is_recent(fresh, now))
        self.assertFalse(tg.is_recent(stale, now))

        ts_now = int(time.time())
        pruned = tg._prune_seen(
            {
                "keep": {"ts": ts_now - 3600},
                "drop": {"ts": ts_now - 80 * 3600},
            }
        )
        self.assertIn("keep", pruned)
        self.assertNotIn("drop", pruned)

    def test_headline_and_message_formatting_require_link(self):
        posts = tg.parse_telegram_channel_html(SAMPLE_HTML, channel="war_noir")
        post = posts[0]
        headline = tg.extract_headline(post)
        self.assertIn("Pakistan", headline)
        self.assertNotIn("#", headline)

        msg = tg.format_message(post)
        self.assertIn("Source: Telegram (@war_noir)", msg)
        self.assertIn("Published:", msg)
        self.assertIn("Link: https://t.me/war_noir/26018", msg)
        self.assertIn("Reference: https://x.com/war_noir/status/2132484014174822764", msg)
        self.assertFalse(tg.send_to_ntfy(msg, headline, link=""))


if __name__ == "__main__":
    unittest.main()
