from datetime import date, datetime, timezone
import os
from pathlib import Path
import sys
import tempfile
import json
import os
import time
import unittest

os.environ["MUFAP_TEST_MODE"] = "1"
os.environ.setdefault("MUFAP_NTFY_TOPIC", "mufap-test-topic")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fetch_mufap_nav as mufap


SAMPLE_TAB1_HTML = """
<!DOCTYPE html>
<html>
<body>
  <table class="table table-bordered">
    <thead>
      <tr>
        <th>Sector</th>
        <th>AMC</th>
        <th>Fund</th>
        <th>Category</th>
        <th>Rating</th>
        <th>Benchmark</th>
        <th>Validity Date</th>
        <th>NAV</th>
        <th>YTD</th>
        <th>MTD</th>
        <th>1 Day</th>
      </tr>
    </thead>
    <tbody>
      <tr class="fund-block">
        <td>Open End</td>
        <td>Al Meezan Investment Management Limited</td>
        <td><a href="/FundProfile/FundDetail?FundID=11111">Meezan Islamic Income Fund</a></td>
        <td>Shariah Compliant Income</td>
        <td>A+(f)</td>
        <td>6M PKISRV</td>
        <td>Dec 16, 2026</td>
        <td>55.1234</td>
        <td>8.12%</td>
        <td>0.85%</td>
        <td>0.03%</td>
      </tr>
      <tr class="fund-block">
        <td>Open End</td>
        <td>MCB Investment Management Limited</td>
        <td><a href="/FundProfile/FundDetail?FundID=12737">Alhamra Islamic Income Fund</a></td>
        <td>Shariah Compliant Income</td>
        <td>AA-(f)</td>
        <td>6M PKISRV</td>
        <td>Dec 16, 2026</td>
        <td>109.8122</td>
        <td>9.45%</td>
        <td>0.92%</td>
        <td>0.04%</td>
      </tr>
      <tr class="fund-block">
        <td>Open End</td>
        <td>MCB Investment Management Limited</td>
        <td><a href="/FundProfile/FundDetail?FundID=12733">Alhamra Islamic Stock Fund</a></td>
        <td>Shariah Compliant Equity</td>
        <td>N/A</td>
        <td>KMI-30</td>
        <td>Dec 16, 2026</td>
        <td>29.5500</td>
        <td>22.10%</td>
        <td>2.15%</td>
        <td>0.51%</td>
      </tr>
      <tr class="fund-block">
        <td>Open End</td>
        <td>MCB Investment Management Limited</td>
        <td><a href="/FundProfile/FundDetail?FundID=12743">Alhamra Daily Dividend Fund</a></td>
        <td>Shariah Compliant Income</td>
        <td>AA(f)</td>
        <td>3M PKISRV</td>
        <td>Dec 16, 2026</td>
        <td>100.0000</td>
        <td>8.80%</td>
        <td>0.75%</td>
        <td>0.02%</td>
      </tr>
      <tr class="fund-block">
        <td>Open End</td>
        <td>MCB Investment Management Limited</td>
        <td><a href="/FundProfile/FundDetail?FundID=12999">Alhamra Cash Management Optimizer</a></td>
        <td>Shariah Compliant Money Market</td>
        <td>AA(f)</td>
        <td>3M PKISRV</td>
        <td>Dec 16, 2026</td>
        <td>105.5678</td>
        <td>10.66%</td>
        <td>10.68%</td>
        <td>10.44%</td>
      </tr>
      <tr class="fund-block">
        <td>Open End</td>
        <td>MCB Investment Management Limited</td>
        <td><a href="/FundProfile/FundDetail?FundID=15173">Alhamra Islamic Energy Fund</a></td>
        <td>Shariah Compliant Equity</td>
        <td>N/A</td>
        <td>KMI-30</td>
        <td>Dec 15, 2026</td>
        <td>90.8656</td>
        <td>14.20%</td>
        <td>-0.45%</td>
        <td>-0.96%</td>
      </tr>
      <tr class="fund-block">
        <td>Open End</td>
        <td>MCB Investment Management Limited</td>
        <td><a href="/FundProfile/FundDetail?FundID=12722">MCB DCF Income Fund</a></td>
        <td>Income</td>
        <td>AA-(f)</td>
        <td>6M KIBOR</td>
        <td>Dec 16, 2026</td>
        <td>114.5200</td>
        <td>9.00%</td>
        <td>0.80%</td>
        <td>0.03%</td>
      </tr>
    </tbody>
  </table>
</body>
</html>
"""

SAMPLE_TAB3_HTML = """
<table>
  <thead>
    <tr>
      <th>Sector</th>
      <th>AMC</th>
      <th>Fund</th>
      <th>Category</th>
      <th>Inception Date</th>
      <th>Offer</th>
      <th>Repurchase</th>
      <th>NAV</th>
      <th>Validity Date</th>
    </tr>
  </thead>
  <tbody>
    <tr class="fund-block">
      <td>Open End</td>
      <td>MCB Investment Management Limited</td>
      <td><a href="/FundProfile/FundDetail?FundID=15173">Alhamra Islamic Energy Fund</a></td>
      <td>Shariah Compliant Equity</td>
      <td>Jul 02, 2026</td>
      <td>94.2500</td>
      <td>91.1000</td>
      <td>91.1000</td>
      <td>Dec 16, 2026</td>
    </tr>
  </tbody>
</table>
"""


class MufapNavWatcherTests(unittest.TestCase):
    def test_default_ntfy_topic_matches_requested_topic(self):
        self.assertEqual(
            mufap.DEFAULT_MUFAP_NTFY_TOPIC,
            "isave-funds-mcb-38keg3pdqgddr37ijhtt7jyn",
        )
        self.assertEqual(
            mufap.MUFAP_URL,
            "https://www.mufap.com.pk/Industry/IndustryStatDaily?tab=1",
        )

    def test_parses_all_five_mcb_funds_and_ignores_other_amcs_and_unlisted_funds(self):
        rows = mufap.parse_mufap_html(SAMPLE_TAB1_HTML)
        self.assertEqual(len(rows), 7)

        matched_keys = []
        for row in rows:
            target = mufap.match_target_fund(
                row["fund_name"], amc=row["amc"], fund_id=row["fund_id"]
            )
            if target:
                matched_keys.append(target["key"])

        self.assertEqual(
            matched_keys,
            [
                "islamic_income",
                "islamic_stock",
                "daily_dividend",
                "cash_management_optimizer",
                "islamic_energy",
            ],
        )

    def test_rejects_other_amc_with_similar_fund_name(self):
        self.assertIsNone(
            mufap.match_target_fund(
                "Meezan Islamic Income Fund",
                amc="Al Meezan Investment Management Limited",
                fund_id="11111",
            )
        )
        self.assertIsNone(
            mufap.match_target_fund(
                "Islamic Income Fund",
                amc="NBP Fund Management Limited",
            )
        )
        self.assertIsNone(
            mufap.match_target_fund(
                "MCB DCF Income Fund",
                amc="MCB Investment Management Limited",
                fund_id="12722",
            )
        )
        # Conventional MCB Cash Management Optimizer must NOT match Alhamra Cash Management Optimizer
        self.assertIsNone(
            mufap.match_target_fund(
                "MCB Cash Management Optimizer",
                amc="MCB Investment Management Limited",
                fund_id="12723",
            )
        )
        matched_opt = mufap.match_target_fund(
            "Alhamra Cash Management Optimizer Fund",
            amc="MCB Investment Management Limited",
        )
        self.assertIsNotNone(matched_opt)
        self.assertEqual(matched_opt["key"], "cash_management_optimizer")
        self.assertEqual(matched_opt["canonical_name"], "Alhamra Cash Management Optimizer")

    def test_pkt_timezone_and_stale_yesterday_row_filtering(self):
        rows = mufap.parse_mufap_html(SAMPLE_TAB1_HTML)
        # 2026-12-16 14:30 UTC == 2026-12-16 19:30 PKT (Energy fund still on Dec 15 -> excluded)
        now_utc = datetime(2026, 12, 16, 14, 30, tzinfo=timezone.utc)
        alerts = mufap.evaluate_fund_updates(rows, seen={}, now_utc=now_utc)
        keys = [a["target"]["key"] for a in alerts]
        self.assertEqual(
            keys,
            [
                "islamic_income",
                "islamic_stock",
                "daily_dividend",
                "cash_management_optimizer",
            ],
        )

        # Boundary test: 2026-12-15 19:30 UTC == 2026-12-16 00:30 PKT (already Dec 16 in PKT!)
        pkt_midnight_utc = datetime(2026, 12, 15, 19, 30, tzinfo=timezone.utc)
        alerts_boundary = mufap.evaluate_fund_updates(rows, seen={}, now_utc=pkt_midnight_utc)
        self.assertEqual(len(alerts_boundary), 4)

    def test_dedup_suppresses_repeat_same_day_nav_and_allows_intraday_revision(self):
        rows = mufap.parse_mufap_html(SAMPLE_TAB1_HTML)
        now_utc = datetime(2026, 12, 16, 14, 30, tzinfo=timezone.utc)

        seen = {
            "islamic_income:2026-12-15": {
                "fund_key": "islamic_income",
                "validity_date": "2026-12-15",
                "nav": 109.7703,
                "ts": int(time.time()) - 86_400,
            },
            "islamic_stock:2026-12-16": {
                "fund_key": "islamic_stock",
                "validity_date": "2026-12-16",
                "nav": 29.55,
                "ts": int(time.time()),
            },
            "daily_dividend:2026-12-16": {
                "fund_key": "daily_dividend",
                "validity_date": "2026-12-16",
                "nav": 100.0,
                "ts": int(time.time()),
            },
            "cash_management_optimizer:2026-12-16": {
                "fund_key": "cash_management_optimizer",
                "validity_date": "2026-12-16",
                "nav": 105.5000,  # Intraday revision to 105.5678 -> should trigger update
                "ts": int(time.time()),
            },
        }

        alerts = mufap.evaluate_fund_updates(rows, seen=seen, now_utc=now_utc)
        self.assertEqual(len(alerts), 2)
        self.assertEqual(alerts[0]["target"]["key"], "islamic_income")
        self.assertEqual(alerts[0]["update_type"], "NEW TODAY NAV")
        self.assertAlmostEqual(alerts[0]["baseline_nav"], 109.7703)

        self.assertEqual(alerts[1]["target"]["key"], "cash_management_optimizer")
        self.assertEqual(alerts[1]["update_type"], "UPDATED TODAY NAV")

        title, body = mufap.format_notification(alerts[0])
        self.assertIn("Alhamra Islamic Income Fund NAV: Rs. 109.8122 (Dec 16, 2026)", title)
        self.assertIn("Validity Date: Dec 16, 2026 (PKT)", body)
        self.assertIn("https://www.mufap.com.pk/Industry/IndustryStatDaily?tab=1", body)
        self.assertFalse(mufap.send_to_ntfy(body, title, link=""))

    def test_parses_tab3_columns_with_offer_and_repurchase_prices(self):
        rows = mufap.parse_mufap_html(SAMPLE_TAB3_HTML)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["validity_date"], date(2026, 12, 16))
        self.assertAlmostEqual(row["nav"], 91.10)
        self.assertAlmostEqual(row["offer_price"], 94.25)

    def test_date_format_variants(self):
        self.assertEqual(mufap.parse_mufap_date("Dec 16, 2026"), date(2026, 12, 16))
        self.assertEqual(mufap.parse_mufap_date("16-Dec-2026"), date(2026, 12, 16))
        self.assertEqual(mufap.parse_mufap_date("2026-12-16"), date(2026, 12, 16))
        self.assertEqual(mufap.parse_mufap_date("16/12/2026"), date(2026, 12, 16))

    def test_schedule_gate_skips_before_6pm_weekends_and_when_all_five_updated(self):
        # Wednesday Dec 16, 2026 17:59 PKT == 12:59 UTC -> skip (before 6:00 PM PKT)
        before_6pm = datetime(2026, 12, 16, 12, 59, tzinfo=timezone.utc)
        ok, reason = mufap.evaluate_schedule_gate({}, now_utc=before_6pm)
        self.assertFalse(ok)
        self.assertIn("6:00 PM PKT", reason)

        # Wednesday Dec 16, 2026 18:00 PKT == 13:00 UTC -> allowed
        at_6pm = datetime(2026, 12, 16, 13, 0, tzinfo=timezone.utc)
        ok_at, _ = mufap.evaluate_schedule_gate({}, now_utc=at_6pm)
        self.assertTrue(ok_at)

        # Saturday Dec 19, 2026 19:00 PKT == 14:00 UTC -> skip weekend
        saturday_evening = datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc)
        ok_sat, reason_sat = mufap.evaluate_schedule_gate({}, now_utc=saturday_evening)
        self.assertFalse(ok_sat)
        self.assertIn("Saturday", reason_sat)

        # Sunday Dec 20, 2026 20:00 PKT == 15:00 UTC -> skip weekend
        sunday_evening = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)
        ok_sun, reason_sun = mufap.evaluate_schedule_gate({}, now_utc=sunday_evening)
        self.assertFalse(ok_sun)
        self.assertIn("Sunday", reason_sun)

        # Partial updated today -> still allowed to keep watching
        partial_seen = {
            f"{f['key']}:2026-12-16": {"nav": 100.0, "ts": int(time.time())}
            for f in mufap.TARGET_FUNDS[:-1]
        }
        ok_partial, _ = mufap.evaluate_schedule_gate(partial_seen, now_utc=at_6pm)
        self.assertTrue(ok_partial)

        # All tracked updated today -> stop looking for the rest of Dec 16
        full_seen = {
            f"{f['key']}:2026-12-16": {"nav": 100.0, "ts": int(time.time())}
            for f in mufap.TARGET_FUNDS
        }
        ok_full, reason_full = mufap.evaluate_schedule_gate(full_seen, now_utc=at_6pm)
        self.assertFalse(ok_full)
        self.assertIn(f"All {len(mufap.TARGET_FUNDS)} funds already updated", reason_full)

        # Next weekday (Thursday Dec 17, 2026 18:00 PKT == 13:00 UTC) -> resumes normally
        next_day_6pm = datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc)
        ok_next, _ = mufap.evaluate_schedule_gate(full_seen, now_utc=next_day_6pm)
        self.assertTrue(ok_next)

    def test_parses_behtari_embedded_json_fallback(self):
        sample_html = (
            '<script>self.__next_f.push([1,"\\"initialFund\\":{\\"id\\":\\"65b8cfbc\\",'
            '\\"name\\":\\"Alhamra Cash Management Optimizer\\",\\"type\\":\\"Shariah-Compliant\\",'
            '\\"nav\\":105.5678,\\"nav_dt\\":\\"2026-12-16\\",'
            '\\"ret\\":{\\"1d\\":0.1044,\\"mtd\\":0.1068,\\"ytd\\":0.1066}}"])</script>'
        )
        target = mufap._TARGET_BY_KEY["cash_management_optimizer"]
        rec = mufap.parse_behtari_fund_html(sample_html, target)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["fund_name"], "Alhamra Cash Management Optimizer")
        self.assertAlmostEqual(rec["nav"], 105.5678)
        self.assertEqual(rec["validity_date"], date(2026, 12, 16))
        self.assertEqual(rec["ytd"], "10.66%")

    def test_notification_starts_with_updated_out_of_total_summary(self):
        rows = mufap.parse_mufap_html(SAMPLE_TAB1_HTML)
        now_utc = datetime(2026, 12, 16, 14, 30, tzinfo=timezone.utc)
        alerts = mufap.evaluate_fund_updates(rows, seen={}, now_utc=now_utc)
        title, body = mufap.format_notification(
            alerts[0], updated_count=2, total_tracked=5
        )
        self.assertTrue(
            body.startswith("2/5 funds tracked updated (Dec 16, 2026 PKT)"),
            f"Unexpected notification start: {body[:80]}",
        )
        self.assertIn("Alhamra Islamic Income Fund", body)

    def test_add_update_and_delete_tracked_funds_with_dynamic_count(self):
        original_funds = list(mufap.TARGET_FUNDS)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                cfg_path = Path(tmpdir) / "tracked_funds.json"
                base_count = len(original_funds)
                mufap.save_tracked_funds(original_funds, funds_file=cfg_path)
                self.assertEqual(len(mufap.load_tracked_funds(funds_file=cfg_path)), base_count)

                added = mufap.add_tracked_fund(
                    "Alhamra Islamic Money Market Fund",
                    user_label="Money Market Fund",
                    funds_file=cfg_path,
                )
                self.assertEqual(added["behtari_slug"], "alhamra-islamic-money-market-fund")
                self.assertEqual(len(mufap.TARGET_FUNDS), base_count + 1)

                custom_added = mufap.add_tracked_fund(
                    "Meezan Rozana Amdani Fund",
                    funds_file=cfg_path,
                )
                self.assertEqual(len(mufap.TARGET_FUNDS), base_count + 2)
                self.assertIsNotNone(
                    mufap.match_target_fund(
                        "Meezan Rozana Amdani Fund",
                        amc="Al Meezan Investment Management Limited",
                    )
                )

                updated = mufap.update_tracked_fund(
                    added["key"],
                    canonical_name="Alhamra Islamic Money Market Plan",
                    user_label="ALHMM Plan",
                    funds_file=cfg_path,
                )
                self.assertEqual(updated["canonical_name"], "Alhamra Islamic Money Market Plan")
                self.assertEqual(updated["user_label"], "ALHMM Plan")

                mufap.delete_tracked_fund(updated["key"], funds_file=cfg_path)
                mufap.delete_tracked_fund(custom_added["key"], funds_file=cfg_path)
                reloaded = mufap.load_tracked_funds(funds_file=cfg_path)
                self.assertEqual(len(reloaded), base_count)
        finally:
            mufap.set_target_funds(original_funds)



    def test_forward_dated_nav_and_hbl_pension_funds_match_cleanly(self):
        sample_html = (
            '<script>self.__next_f.push([1,"\"initialFund\":{\"id\":\"c842\",'
            '\"name\":\"HBL Islamic Pension Fund - Equity Sub-Fund\",\"type\":\"Shariah-Compliant\",'
            '\"nav\":1212.7948,\"nav_dt\":\"2026-12-17\",'
            '\"ret\":{\"1d\":-0.0146,\"mtd\":-0.047,\"ytd\":-0.0071}}"])</script>'
        )
        esf_target = mufap._TARGET_BY_KEY["hbl_ipf_esf"]
        esf_rec = mufap.parse_behtari_fund_html(sample_html, esf_target)
        self.assertIsNotNone(esf_rec)
        self.assertIn("HBL", esf_rec["amc"])
        self.assertIsNotNone(
            mufap.match_target_fund(esf_rec["fund_name"], amc=esf_rec["amc"])
        )

        # Forward-dated Cash Management Optimizer (2026-12-18 published on 2026-12-17 PKT)
        cmo_rec = {
            "fund_id": "",
            "fund_name": "Alhamra Cash Management Optimizer",
            "amc": "MCB Investment Management Limited",
            "category": "Money Market",
            "nav": 105.6275,
            "nav_raw": "105.6275",
            "offer_price": None,
            "repurchase_price": None,
            "ytd": "10.66%",
            "mtd": "10.68%",
            "one_day": "10.44%",
            "validity_date": date(2026, 12, 18),
            "validity_raw": "2026-12-18",
        }
        now_utc = datetime(2026, 12, 17, 15, 30, tzinfo=timezone.utc)
        alerts = mufap.evaluate_fund_updates([esf_rec, cmo_rec], seen={}, now_utc=now_utc)
        self.assertEqual(len(alerts), 2)
        keys = {a["target"]["key"] for a in alerts}
        self.assertEqual(keys, {"hbl_ipf_esf", "cash_management_optimizer"})


    def test_parses_hbl_official_fund_prices_and_prefers_newer_date(self):
        hbl_html = """
        <table>
          <tbody>
            <tr><th colspan="4">Pension Funds</th></tr>
            <tr class="th-secondary">
              <th>Fund Name</th><th>Offer (Rs.)</th><th>Redemption (Rs.)</th><th>Date Applicable</th>
            </tr>
            <tr>
              <td>HBL Islamic Pension Fund Equity Sub Fund</td>
              <td>1,265.4831</td><td>1,217.1910</td><td>December 18, 2026</td>
            </tr>
            <tr>
              <td>HBL Islamic Pension Fund Debt Sub Fund</td>
              <td>372.0142</td><td>357.8178</td><td>December 18, 2026</td>
            </tr>
            <tr>
              <td>HBL Islamic Pension Fund Money Market Sub Fund</td>
              <td>353.0612</td><td>339.5880</td><td>December 18, 2026</td>
            </tr>
          </tbody>
        </table>
        """
        rows = mufap.parse_hbl_fund_prices_html(hbl_html)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["validity_date"], date(2026, 12, 18))
        self.assertAlmostEqual(rows[0]["nav"], 1217.1910)
        self.assertEqual(rows[0]["source_url"], "https://www.hblasset.com/fund-prices/")

        # Simulate stale Dec 17 Behtari row arriving alongside fresh Dec 18 HBL primary row
        stale_behtari = {
            **rows[0],
            "nav": 1212.7948,
            "validity_date": date(2026, 12, 17),
            "source_url": "https://behtari.com/mutual-funds/hbl-islamic-pension-fund-equity-sub-fund",
        }
        now_utc = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
        alerts = mufap.evaluate_fund_updates([stale_behtari, *rows], seen={}, now_utc=now_utc)
        self.assertEqual(len(alerts), 3)
        esf_alert = next(a for a in alerts if a["target"]["key"] == "hbl_ipf_esf")
        self.assertAlmostEqual(esf_alert["row"]["nav"], 1217.1910)
        _, body = mufap.format_notification(esf_alert, updated_count=4, total_tracked=8)
        self.assertIn("Source: HBL Asset Management Fund Prices", body)
        self.assertIn("Link: https://www.hblasset.com/fund-prices/", body)

    def test_parses_mcbfunds_official_table_and_text_cards(self):
        mcb_table_html = """
        <table>
          <thead>
            <tr><th>Fund Name</th><th>Offer (Rs.)</th><th>Redemption (Rs.)</th><th>Applicable Date</th></tr>
          </thead>
          <tbody>
            <tr><td>Alhamra Islamic Stock Fund</td><td>30.2000</td><td>29.5500</td><td>December 18, 2026</td></tr>
          </tbody>
        </table>
        """
        rows = mufap.parse_mcbfunds_html(mcb_table_html)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["nav"], 29.55)
        self.assertEqual(rows[0]["validity_date"], date(2026, 12, 18))
        self.assertEqual(rows[0]["source_url"], "https://www.mcbfunds.com/fund-prices/")

        mcb_div_html = """
        <div class="fund-card">
          <h3>Alhamra Islamic Income Fund</h3>
          <div>December 18, 2026</div>
          <div>111.5000</div>
          <div>109.9500</div>
        </div>
        """
        div_rows = mufap.parse_mcbfunds_html(mcb_div_html)
        self.assertEqual(len(div_rows), 1)
        self.assertEqual(div_rows[0]["fund_name"], "Alhamra Islamic Income Fund")
        self.assertAlmostEqual(div_rows[0]["nav"], 109.95)
        self.assertEqual(div_rows[0]["validity_date"], date(2026, 12, 18))


    def test_triggers_cc_statement_monitor_once_per_day_when_all_funds_updated(self):
        orig_post = mufap._http_post_bytes
        calls = []
        status_to_return = {"code": 204}

        def fake_post(url, data, headers=None, timeout=15):
            calls.append((url, data, headers or {}))
            return status_to_return["code"]

        try:
            mufap._http_post_bytes = fake_post
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "seen.json"
                seen = {}
                today = date(2026, 12, 18)

                # Missing token -> skips cleanly without posting
                ok_no_tok = mufap.trigger_cc_statement_monitor(
                    seen, today, dispatch_token="", state_file=state_path
                )
                self.assertFalse(ok_no_tok)
                self.assertEqual(len(calls), 0)

                # HTTP 500 -> does not mark dispatched so next run retries
                status_to_return["code"] = 500
                ok_fail = mufap.trigger_cc_statement_monitor(
                    seen, today, dispatch_token="tok_test", state_file=state_path
                )
                self.assertFalse(ok_fail)
                self.assertFalse(mufap.is_cc_monitor_dispatched_for_date(seen, today))

                # HTTP 204 -> succeeds, persists marker, sends exact Bearer header & JSON ref
                status_to_return["code"] = 204
                ok = mufap.trigger_cc_statement_monitor(
                    seen, today, dispatch_token="tok_test", state_file=state_path
                )
                self.assertTrue(ok)
                self.assertTrue(mufap.is_cc_monitor_dispatched_for_date(seen, today))
                self.assertIn("cc-statement-monitor/actions/workflows/statement-monitor.yml/dispatches", calls[-1][0])
                self.assertEqual(calls[-1][2].get("Authorization"), "Bearer tok_test")
                self.assertEqual(calls[-1][1], b'{"ref": "main"}')
                self.assertTrue(state_path.exists())

                # Repeat same day -> suppressed
                count_before = len(calls)
                ok_repeat = mufap.trigger_cc_statement_monitor(
                    seen, today, dispatch_token="tok_test", state_file=state_path
                )
                self.assertFalse(ok_repeat)
                self.assertEqual(len(calls), count_before)

                # Next day -> triggers again
                next_day = date(2026, 12, 21)
                ok_next = mufap.trigger_cc_statement_monitor(
                    seen, next_day, dispatch_token="tok_test", state_file=state_path
                )
                self.assertTrue(ok_next)
                self.assertEqual(len(calls), count_before + 1)

                # Ensure dispatch marker does not inflate updated fund count
                updated_cnt, total_cnt = mufap.count_updated_funds_for_date(seen, today)
                self.assertEqual(updated_cnt, 0)
                self.assertEqual(total_cnt, len(mufap.TARGET_FUNDS))
        finally:
            mufap._http_post_bytes = orig_post


    def test_batch_notification_combines_multiple_funds_into_single_message_and_syncs_back(self):
        rows = mufap.parse_mufap_html(SAMPLE_TAB1_HTML)
        now_utc = datetime(2026, 12, 16, 14, 30, tzinfo=timezone.utc)
        alerts = mufap.evaluate_fund_updates(rows, seen={}, now_utc=now_utc)
        self.assertGreaterEqual(len(alerts), 2)

        title, body, click_link = mufap.format_batch_notification(
            alerts, updated_count=len(alerts), total_tracked=len(mufap.TARGET_FUNDS)
        )
        self.assertIn(f"{len(alerts)}/{len(mufap.TARGET_FUNDS)} Funds Updated", title)
        title.encode("latin-1")  # HTTP header encoding safety
        self.assertTrue(
            body.startswith(f"{len(alerts)}/{len(mufap.TARGET_FUNDS)} funds tracked updated (Dec 16, 2026 PKT)")
        )
        for alert in alerts:
            self.assertIn(f"• {alert['target']['canonical_name']}: Rs. ", body)
            self.assertIn("[Dec 16, 2026]", body)
        self.assertTrue(click_link.startswith("https://"))

        # Verify _sync_seen_from_ntfy parses ALL funds back out of the single digest message
        orig_get = mufap._http_get_text
        orig_test_mode = os.environ.get("MUFAP_TEST_MODE")
        try:
            os.environ["MUFAP_TEST_MODE"] = "0"
            ev = json.dumps(
                {
                    "event": "message",
                    "time": int(now_utc.timestamp()),
                    "title": title,
                    "message": body,
                }
            )
            mufap._http_get_text = lambda url, headers=None, timeout=15: (200, ev)
            synced = mufap._sync_seen_from_ntfy({})
            for alert in alerts:
                skey = mufap._make_state_key(alert["target"]["key"], "2026-12-16")
                self.assertIn(skey, synced, f"Missing {skey} after syncing batch digest")
                self.assertAlmostEqual(synced[skey]["nav"], float(alert["row"]["nav"]), places=4)
        finally:
            mufap._http_get_text = orig_get
            if orig_test_mode is None:
                os.environ.pop("MUFAP_TEST_MODE", None)
            else:
                os.environ["MUFAP_TEST_MODE"] = orig_test_mode


    def test_pending_fund_names_listed_in_single_and_batch_notifications_without_sync_pollution(self):
        rows = mufap.parse_mufap_html(SAMPLE_TAB1_HTML)
        now_utc = datetime(2026, 12, 16, 14, 30, tzinfo=timezone.utc)
        alerts = mufap.evaluate_fund_updates(rows, seen={}, now_utc=now_utc)
        updated_keys = {a["target"]["key"] for a in alerts}
        pending = [t["canonical_name"] for t in mufap.TARGET_FUNDS if t["key"] not in updated_keys]
        self.assertTrue(len(pending) >= 1)

        # Single-fund notification includes pending list
        _, single_body = mufap.format_notification(
            alerts[0],
            updated_count=1,
            total_tracked=len(mufap.TARGET_FUNDS),
            pending_names=pending,
        )
        self.assertIn(f"Pending ({len(pending)}):", single_body)
        for pname in pending:
            self.assertIn(f"◦ {pname}", single_body)

        # Batch notification includes pending list
        title, batch_body, _ = mufap.format_batch_notification(
            alerts,
            updated_count=len(alerts),
            total_tracked=len(mufap.TARGET_FUNDS),
            pending_names=pending,
        )
        self.assertIn(f"Pending ({len(pending)}):", batch_body)
        for pname in pending:
            self.assertIn(f"◦ {pname}", batch_body)

        # Empty pending list shows None message
        _, done_body, _ = mufap.format_batch_notification(
            alerts,
            updated_count=len(mufap.TARGET_FUNDS),
            total_tracked=len(mufap.TARGET_FUNDS),
            pending_names=[],
        )
        self.assertIn("Pending: None (all tracked funds updated)", done_body)

        # Verify _sync_seen_from_ntfy does NOT record pending funds as updated
        orig_get = mufap._http_get_text
        orig_test_mode = os.environ.get("MUFAP_TEST_MODE")
        try:
            os.environ["MUFAP_TEST_MODE"] = "0"
            ev = json.dumps(
                {
                    "event": "message",
                    "time": int(now_utc.timestamp()),
                    "title": title,
                    "message": batch_body,
                }
            )
            mufap._http_get_text = lambda url, headers=None, timeout=15: (200, ev)
            synced = mufap._sync_seen_from_ntfy({})
            for target in mufap.TARGET_FUNDS:
                if target["key"] not in updated_keys:
                    self.assertNotIn(mufap._make_state_key(target["key"], "2026-12-16"), synced)
        finally:
            mufap._http_get_text = orig_get
            if orig_test_mode is None:
                os.environ.pop("MUFAP_TEST_MODE", None)
            else:
                os.environ["MUFAP_TEST_MODE"] = orig_test_mode

if __name__ == "__main__":
    unittest.main()
