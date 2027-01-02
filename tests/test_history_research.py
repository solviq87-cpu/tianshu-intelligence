"""Research stays separate from formal daily admission."""
from unittest import TestCase
from datetime import date, timedelta
from tianshu.history_research import analyze, chart_points


def history():
    return [dict(entity_id="SH:stock:609999", trade_date=str(date(2025, 1, 1)+timedelta(days=i)),
                 open_cny=10, high_cny=10, low_cny=10, close_cny_unadjusted=10,
                 volume_shares=100, amount_cny=1000) for i in range(81)]


class HistoricalResearchTests(TestCase):
    def test_index_alignment_and_future_cutoff(self):
        from tianshu.history_research import study_fields
        data = history()
        data[-1].update(high_cny=11, close_cny_unadjusted=11, amount_cny=1100)
        index = [[v["trade_date"], 100] for v in data]
        def observed(series):
            return {r["name"]: r["hit"] for r in study_fields(data, series)["rules"]}
        results = observed(index)
        self.assertIs(results["相对强弱RS"], True)
        self.assertEqual(results, observed(index + [["2025-04-01", 200]]))
        gap = observed(index[:-5]+index[-4:])
        self.assertIsNone(gap["相对强弱RS"])
        self.assertEqual(gap, observed(None))

    def test_dated_fields_stay_out_of_earlier_reviews(self):
        from tianshu.history_research import review_fields, study_fields
        from tianshu.history_workspace import components
        bars = history()
        bars[-1].update(high_cny=11, close_cny_unadjusted=11)
        extra = dict(turnover_pct="5.20", float_cap_cny="6000000000", total_cap_cny="9000000000")
        last = study_fields(bars, extra=extra)
        previous = {}
        review_fields(previous, bars[:-1], None)
        def turnover(study):
            return next(r["hit"] for r in study["rules"] if r["name"] == "换手承接")
        self.assertIs(turnover(last), True)
        self.assertIsNone(turnover(previous["study"]))
        self.assertTrue(components(bars, extra)["十四条件"][0]["hit"])
        self.assertIsNone(previous["pool_checks"]["十四条件"][0]["hit"])
        self.assertEqual(len(previous["pool_checks"]["洗盘观察"]), 4)
        self.assertEqual(previous["drawdown"], 0)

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

    def test_current_rules_separate_close_data_from_missing_inputs(self):
        from tianshu.history_research import study_fields
        bars = history()
        bars[-1].update(close_cny_unadjusted=11, high_cny=11, volume_shares=200, amount_cny=2100)
        result = study_fields(bars)
        rules = {r["name"]:r["hit"] for r in result["rules"]}
        self.assertTrue(rules["平台突破"])
        self.assertIsNone(rules["竞价确认"])
        self.assertIsNone(rules["资金持续性"])
        self.assertTrue(next(r["hit"] for r in result["plays"] if r["name"] == "平台放量突破"))
        self.assertTrue(all(f["missing"] for f in result["families"]))
        bars[-2]["volume_shares"] = None
        changed = study_fields(bars)
        self.assertIsNone(next(r["hit"] for r in changed["rules"] if r["name"] == "平台突破"))

    def test_return_display_rounds_once_from_closes(self):
        bars = history()[:3]
        for bar, price in zip(bars, (107, 108, 107)):
            bar.update(close_cny_unadjusted=price, source_time=None, received_time=None)
        first, up, down = chart_points(bars)
        self.assertIsNone(first["pct_display"])
        self.assertEqual(up["pct_display"], "0.93")
        self.assertEqual(down["pct"], -0.926)
        self.assertEqual(down["pct_display"], "-0.93")
