"""Research stays separate from formal daily admission."""
from unittest import TestCase
from datetime import date, timedelta
from tianshu.history_research import analyze, chart_points


def history():
    return [dict(entity_id="SH:stock:609999", trade_date=str(date(2025, 1, 1)+timedelta(days=i)),
                 open_cny=10, high_cny=10, low_cny=10, close_cny_unadjusted=10,
                 volume_shares=100, amount_cny=1000) for i in range(81)]


class HistoricalResearchTests(TestCase):
    def test_future_bar_only_changes_outcome(self):
        data = history()
        day = data[-1]["trade_date"]
        first = analyze(data, day)
        data[-1].update(high_cny=11, close_cny_unadjusted=11, amount_cny=1100)
        second = analyze(data, day)
        self.assertEqual(first["review"][-1]["rules"], second["review"][-1]["rules"])
        self.assertEqual(second["review"][-1]["change"], 10)
        self.assertIn("箱体收盘突破", second["hits"])
        self.assertNotIn("箱体收盘突破", first["hits"])

    def test_missing_volume_keeps_price_rules(self):
        data = history()
        data[-2]["volume_shares"] = None
        result = analyze(data, data[-1]["trade_date"])
        rules = {r["name"]:r["hit"] for r in result["rules"]}
        self.assertIsNone(rules["倍量过左峰"])
        self.assertIs(rules["箱体收盘突破"], False)

    def test_conflicting_peer_keeps_facts_only(self):
        data = history()
        peer = dict(data[-1], high_cny=11, auction_shares=100, auction_wan=0)
        result = analyze(data, data[-1]["trade_date"], peer)
        self.assertEqual(result["state"], "待核")
        self.assertEqual(result["last"]["high_cny"], 10)
        self.assertNotIn("signal_id", result)

    def test_chart_does_not_fill_missing_previous_or_publication(self):
        bars = history()[:4]
        for bar in bars:
            bar.update(source_time=None, received_time="2025-02-01T10:00:00+08:00")
        bars[1]["close_cny_unadjusted"] = None
        bars[3]["close_cny_unadjusted"] = 11
        points = chart_points(bars)
        self.assertIsNone(points[2]["pct"])
        self.assertEqual(points[3]["pct"], 10)
        self.assertIsNone(points[3]["source_time"])
        self.assertEqual(points[3]["time"], bars[3]["trade_date"])
