import os
from pathlib import Path
import sys
import time
import unittest

os.environ.setdefault("F1_NTFY_TOPIC", "f1-dedup-test-topic")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fetch_f1_news as f1


class Formula1ModuleTests(unittest.TestCase):
    def test_default_topic_matches_requested_ntfy_channel(self):
        self.assertEqual(f1.DEFAULT_F1_NTFY_TOPIC, "f1-race-alerts-7q4m9x2k8v6p")

    def test_relevant_f1_topics_are_accepted(self):
        cases = [
            "Carlos Sainz signs multi-year contract extension with Williams F1",
            "Red Bull team principal Christian Horner steps down amid leadership reshuffle",
            "FIA introduces new 2026 engine regulations and power unit compression ratio rules",
            "Max Verstappen handed five-place grid penalty after FIA stewards verdict",
            "Ferrari protests FIA decision over flexible wing technical directive",
            "Mercedes confirms Kimi Antonelli to replace Lewis Hamilton for F1 seat",
            "Lando Norris hit with 10-second time penalty and penalty points for track limits",
            "Alpine appoints new technical director after poaching senior engineer from Aston Martin",
            "FIA disqualifies Russell after post-race technical infringement",
        ]
        for title in cases:
            with self.subTest(title=title):
                self.assertTrue(
                    f1.is_relevant_f1_news({"title": title, "summary": ""}, dedicated_f1_feed=True)
                )

    def test_fluff_and_non_f1_series_are_rejected(self):
        rejected = [
            ("How to watch the Qatar Grand Prix live stream and TV schedule", True),
            ("Who got your Qatar GP Driver of the Day vote?", True),
            ("MotoGP stewards hand Bagnaia grid penalty at Valencia", True),
            ("NASCAR fines team crew chief after Daytona inspection", False),
            ("Formula 1 Fantasy tips and power rankings ahead of Abu Dhabi", True),
            ("Verstappen praises fans in Doha ahead of weekend", True),
            ("F1 drivers pay tribute after Marc Marquez announces MotoGP retirement", True),
            ("Toto Wolff reveals extent of George Russell's Qatar GP damage", True),
            ("Rate the race: 2026 Qatar Grand Prix | Formula 1", True),
            ("Gary Anderson's verdict on first 2027 flip-flop F1 wing", True),
        ]
        for title, dedicated in rejected:
            with self.subTest(title=title):
                self.assertFalse(
                    f1.is_relevant_f1_news({"title": title, "summary": ""}, dedicated_f1_feed=dedicated)
                )

    def test_cross_source_penalty_duplicate_is_suppressed(self):
        autosport = {
            "title": "Max Verstappen handed five-place grid drop after FIA stewards ruling in Qatar",
            "summary": (
                "FIA stewards have penalised Red Bull driver Max Verstappen with a five-place "
                "grid penalty following an impeding infringement during Qatar Grand Prix qualifying."
            ),
            "link": "https://www.autosport.com/f1/news/verstappen-grid-drop-qatar/12345/",
        }
        bbc = {
            "title": "Verstappen given grid penalty by stewards in Qatar",
            "summary": "Red Bull's Max Verstappen has been penalised by the FIA for impeding in Qatar.",
            "link": "https://www.bbc.co.uk/sport/formula1/articles/c123456?at_medium=RSS",
        }
        self.assertTrue(f1._same_article_entries(autosport, bbc))

        seen = {
            "story-ver-1": f1.build_memory_record(
                autosport, "Autosport F1", "story-ver-1", "NEW STORY"
            )
        }
        classification, _, _ = f1.evaluate_entry_against_memory(bbc, seen, "BBC Sport F1")
        self.assertEqual(classification, "DUPLICATE")

    def test_cross_source_contract_and_team_principal_duplicates_are_suppressed(self):
        first_contract = {
            "title": "Oscar Piastri signs multi-year contract extension with McLaren",
            "summary": "McLaren has confirmed a new multi-year deal keeping Oscar Piastri at the team.",
            "link": "https://www.motorsport.com/f1/news/piastri-mclaren-extension/101/",
        }
        second_contract = {
            "title": "McLaren extends Piastri on new multi-year deal - The Race",
            "summary": "Oscar Piastri commits his future to McLaren with a contract renewal.",
            "link": "https://www.the-race.com/formula-1/mclaren-piastri-new-deal/",
        }
        self.assertTrue(f1._same_article_entries(first_contract, second_contract))

        first_tp = {
            "title": "Aston Martin team principal Andy Cowell steps down from F1 role",
            "summary": "Aston Martin confirmed team boss Andy Cowell is leaving his post.",
            "link": "https://www.autosport.com/f1/news/cowell-leaves-aston/202/",
        }
        second_tp = {
            "title": "Aston Martin F1 boss Cowell departs team",
            "summary": "Team principal Andy Cowell exits Aston Martin.",
            "link": "https://www.racefans.net/2026/11/29/cowell-exits-aston-martin/",
        }
        self.assertTrue(f1._same_article_entries(first_tp, second_tp))

    def test_cross_source_engine_regulation_duplicate_is_suppressed(self):
        first_reg = {
            "title": "FIA approves 2026 power unit regulations tweak after engine parity talks",
            "summary": "The FIA approved updated 2026 engine rules following discussions with manufacturers.",
            "link": "https://www.autosport.com/f1/news/fia-2026-pu-rules/303/",
        }
        second_reg = {
            "title": "FIA approves updated 2026 F1 engine rules after parity talks",
            "summary": "Power unit regulations for 2026 have been updated by the FIA.",
            "link": "https://www.motorsport.com/f1/news/fia-2026-engine-regulations/304/",
        }
        self.assertTrue(f1._same_article_entries(first_reg, second_reg))

        drs_autosport = {
            "title": "FIA explores DRS return alongside push-to-pass system for F1’s V8 engines",
            "summary": "The FIA is exploring bringing back DRS alongside V8 engines.",
            "link": "https://www.autosport.com/f1/news/fia-drs-v8/305/",
        }
        drs_racefans = {
            "title": "Spotlight: Formula 1 could reintroduce DRS along with V8 turbo hybrids in 2030 | Brief",
            "summary": "Formula 1 could reintroduce DRS along with V8 turbo hybrid engines.",
            "link": "https://www.racefans.net/2026/11/29/drs-v8-2030/",
        }
        self.assertTrue(f1._same_article_entries(drs_autosport, drs_racefans))

    def test_unrelated_f1_stories_are_not_duplicates(self):
        first = {
            "title": "FIA hands Charles Leclerc 10-second time penalty in Qatar",
            "summary": "Ferrari driver Charles Leclerc was penalised for track limits.",
            "link": "https://www.autosport.com/f1/news/leclerc-penalty/1/",
        }
        second = {
            "title": "Williams confirms Carlos Sainz contract extension through 2028",
            "summary": "Williams signed Carlos Sainz to a new multi-year contract.",
            "link": "https://www.autosport.com/f1/news/sainz-extension/2/",
        }
        self.assertFalse(f1._same_article_entries(first, second))

    def test_fia_investigation_evolving_to_penalty_is_significant_update(self):
        initial = {
            "title": "FIA stewards summon George Russell for investigation over Qatar pit-lane incident",
            "summary": "Mercedes driver George Russell has been summoned by FIA stewards for an investigation.",
            "link": "https://www.autosport.com/f1/news/russell-summoned/10/",
        }
        stored = f1.build_memory_record(initial, "Autosport F1", "story-rus-1", "NEW STORY")
        seen = {"story-rus-1": stored}

        verdict = {
            "title": "FIA stewards hand George Russell 10-second time penalty over Qatar pit-lane incident",
            "summary": "The FIA verdict handed Mercedes driver George Russell a 10-second time penalty.",
            "link": "https://www.autosport.com/f1/news/russell-penalty-verdict/11/",
        }
        classification, matched_key, _ = f1.evaluate_entry_against_memory(
            verdict, seen, "Autosport F1"
        )
        self.assertEqual(classification, "SIGNIFICANT UPDATE")
        self.assertEqual(matched_key, "story-rus-1")

    def test_72_hour_retention_and_clean_message_format(self):
        self.assertEqual(f1.SEEN_SCAN_HOURS, 72)
        now = time.time()
        pruned = f1._prune_seen(
            {
                "fresh": {"ts": int(now - 24 * 3600), "tt": "fia,penalty"},
                "expired": {"ts": int(now - 80 * 3600), "tt": "old,f1"},
            }
        )
        self.assertIn("fresh", pruned)
        self.assertNotIn("expired", pruned)

        entry = {
            "title": "FIA issues technical directive on 2026 engine regulations",
            "summary": "The FIA issued a new technical directive clarifying 2026 power unit rules.",
            "link": "https://www.autosport.com/f1/news/fia-td-2026/999/",
        }
        msg = f1.format_message(entry, "Autosport F1", story_type="NEW STORY")
        self.assertIn("Summary:", msg)
        self.assertNotIn("Key Facts:", msg)
        self.assertIn("Source: Autosport F1", msg)
        self.assertIn("Story Type: NEW STORY", msg)
        self.assertIn("Link: https://www.autosport.com/f1/news/fia-td-2026/999/", msg)
        self.assertFalse(f1.send_to_ntfy(msg, title="Test", link=""))


if __name__ == "__main__":
    unittest.main()
