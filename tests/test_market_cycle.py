from datetime import date, timedelta
from unittest import TestCase
from tianshu.market_cycle import formal, historical, members
from tianshu.history_local import _RECORD
from tianshu.rotation import rotation
from tests.test_rotation import reviewed


class Cycle(TestCase):
    def test_verified_close_and_missing_clocks(self):
        days = [reviewed(False), reviewed(True)]
        self.assertNotIn("rates", rotation(days[1], days[:1])["cycle"][-1])
        for run in days:
            for row in run["rows"]:
                row["source_time"] = row["received_time"] = run["as_of"]
        result = rotation(days[1], days[:1])["cycle"][-1]
        self.assertEqual(result["rates"]["1"], dict(total=2, promoted=1, rate=50))
        self.assertEqual(len(result["groups"]["触板未封"]), 1)
        self.assertNotIn("炸板", result["groups"])
        self.assertNotIn("一字板", result["groups"])

    def test_denominator_exclusions_and_zero(self):
        bar = dict(low="9", high="11", open="10", close="10", upper_limit="11")
        rows = dict(a=dict(bar=bar, price=10), b=dict(bar=dict(no_price_limit=True)),
                    c=dict(bar={}), d=dict(bar=bar, price=10))
        frame = dict(rows=rows, streaks={}, timed=True, linked=set("abc"),
                     market=dict(trade_date="2026-07-07", complete=False))
        previous = dict(streaks=dict.fromkeys("abcde", 2), sealed_ids=set("abcde"), timed=True)
        run = dict(batch_id="test", mode="daily", as_of="2026-07-07T15:05:00+08:00",
                   _cycle_scope=True, excluded=[dict(entity_id="e", reason="停牌")])
        got = formal(frame, previous, run)
        self.assertEqual(got["rates"]["2"], dict(total=1, promoted=0, rate=0))
        self.assertEqual(got["excluded"], {"无价格限制":1, "限价缺证":1, "停牌":1, "身份、来源或前收不可比":1})
        self.assertEqual(got["mother"], 5)
        frame["market"]["facts"] = ["前日连板与已核历史冲突，梯队待核"]
        self.assertNotIn("rates", formal(frame, previous, run))

    def test_selected_candles_stop_at_day(self):
        dates = [(date(2020,1,1)+timedelta(days=i)).isoformat() for i in range(50)]
        m = dict(day=dates[-1], rows=[dict(code="A")],
                 indexes=[dict(code="000001.SH", series=[(d,1) for d in dates])])
        def view(last):
            raw = b"".join(_RECORD.pack(int(d.replace("-","")),10,12,9,last if d==dates[-1] else 10,
                                        1.,10,0) for d in dates)
            w = {"A":(raw,)}
            return historical(m,{},w)["series"][:-1], members(m,{},w,dates[-2],"flat","",0)
        a = view(9)
        self.assertEqual(a,view(12))
        self.assertEqual(a[1]["rows"][0]["bars"][-1][0],dates[-2])

    def test_research_duplicates_overlap_and_maturity(self):
        from tianshu.market_cycle import by_phase
        series = [dict(day=str(i), phase="修复") for i in range(4)]
        review = [dict(day=str(i), next_day=str(i+1), change=v,
                       study=dict(plays=[dict(name="试验", hit=True)])) for i,v in enumerate([2,5,-1,2])]
        sample = dict(entity="A", review=review)
        one, = by_phase(series,dict(rows=[sample,sample]))
        self.assertEqual((one["records"], one["count"], one["ratio"]), (3,2,2))
        with self.assertRaises(ValueError):
            by_phase(series,dict(rows=[sample, dict(entity="A", review=[review[0] | {"change":-1}])]))

    def test_provider_limit_observation_without_path_or_inferred_rate(self):
        from tianshu.market_cycle import local_limits
        row = dict(state="有成交记录", roster_status="正常交易", high="12", low="12", close="12")
        item = dict(ZTPrice="12.00", DTPrice="8.00", EverZTCount="2", TPFlag="0",
                    ZTDate_Recent="20261231", HqDate="20261231")
        def read(r=row, **changes):
            return local_limits(r,item|changes,"2026-12-31",1)
        self.assertEqual(read()["tags"], ["收盘达上限","一字板","2板"])
        self.assertEqual(read(row|dict(low="10", close="11"))["tags"], ["触板未封"])
        self.assertNotIn("reported",read(row|dict(roster_status="简称待核")))
        self.assertNotIn("reported",read(ZTDate_Recent="20261230"))
        self.assertNotIn("reported",read(EverZTCount="0"))
        self.assertNotIn("upper",read(ZTPrice="0.00", DTPrice="0.00"))
        self.assertNotIn("upper",read(ZTPrice="11.99"))
        self.assertIsNone(read(HqDate="20270104"))
