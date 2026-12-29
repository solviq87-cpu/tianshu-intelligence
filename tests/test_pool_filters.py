"""Isolated evidence-contract tests. Nothing here is a market observation."""

from copy import deepcopy
from unittest import TestCase

from tianshu.pool_filters import scan_order, scan_prefilter
from tianshu.pools import project_pools
from tests.test_pools import DAY, CUT, SOURCE, analyzed, batch, candles


def stamp(hm):
    return f"{DAY}T{hm}:00+08:00"


def sample(*levels):
    run, session, packets = batch(None), batch(None), []
    run["rows"], session["rows"] = [], []
    for index, level in enumerate(levels):
        entity = f"SH:stock:990{index:03d}"
        row = analyzed([])
        row.update(entity_id=entity, signal_id=f"signal-{index}")
        run["rows"].append(row)
        board = dict(streak=level, previous_streak=level - 1, sector_streak=max(levels), breaks=0,
                     first_at=stamp("10:00"), last_at=stamp("10:00"), amount_cny=row["amount"],
                     seal_shares=7000, touched=True, confirmed_close=True, sealed=True)
        session["rows"].append(dict(entity_id=entity, name=row["name"], sector=row["sector"],
                                    prior=row["prior"], price=row["price"], events=[], focus=False,
                                    kind="close", status="观察", relay=board, source_time=stamp("15:00"),
                                    received_time=stamp("15:01"), valid_until=stamp("16:40")))
        packets.append(dict(schema_version=0, entity_id=entity, source="synthetic-feed", quality="available",
                            source_time=SOURCE, received_time=SOURCE,
                            payload=dict(entity_id=entity, trade_date=DAY, batch_id="A", upstream="synthetic",
                                         known_at=SOURCE, evidence_ref=f"test-{index}", level=level,
                                         target_level=level + 1, archive="first" if level == 1 else "relay",
                                         sector=row["sector"], market_height=max(levels),
                                         reasons=["有效归档样例"], valid_from=stamp("15:20"),
                                         valid_until=stamp("16:20"), revoked_at=None)))
    return run, session, packets


def projected(run, session, packets):
    return {v["name"]: v for v in project_pools(run, session=session, relay_reviews=packets)}


class RelayProjection(TestCase):
    def test_reuses_original_signals_and_never_promotes_streak_alone(self):
        data = sample(1, 2, 2, 2, 4)
        run, session, packets = data
        packets[2]["payload"]["target_level"] = None
        packets[3]["payload"]["target_level"] = 4
        before = deepcopy(data)
        empty = projected(run, session, [])
        self.assertEqual(empty["二进三"]["state"], "not_run")
        result = projected(*data)
        self.assertEqual(data, before)
        self.assertEqual([m["signal_id"] for m in result["一进二"]["members"]], ["signal-0"])
        relay = result["连板接力"]["members"]
        self.assertEqual([m["signal_id"] for m in relay], [f"signal-{i}" for i in range(1, 5)])
        self.assertEqual(result["二进三"]["members"], relay[:2])
        self.assertTrue(all(not m["formal"] for m in relay))
        self.assertEqual(result["系统精选"]["state"], "not_run")
        self.assertEqual(result["全部命中"]["members"], [])
        reduced = projected(run, session, packets[:2])
        self.assertEqual(reduced["连板接力"]["state"], "partial")
        self.assertEqual(reduced["连板接力"]["missing"], 3)
        self.assertEqual(reduced["二进三"]["missing"], 2)
        self.assertEqual(reduced["一进二"]["state"], "ready")

    def test_window_invalidation_retains_reasons_and_does_not_restore_risk(self):
        data = sample(2, 2, 2, 2, 2)
        run, session, packets = data
        packets[0]["payload"]["valid_from"] = CUT
        packets[1]["payload"]["valid_until"] = CUT
        packets[2]["payload"]["revoked_at"] = SOURCE
        packets[3]["payload"]["valid_from"] = stamp("16:01")
        run["rows"][4].update(status="blocked", reasons=["原公告否决"])
        pools = projected(*data)
        for name in ("连板接力", "二进三"):
            pool = pools[name]
            self.assertEqual([m["signal_id"] for m in pool["members"]], ["signal-0"])
            self.assertEqual(pool["members"][0]["valid_from"], CUT)
            self.assertEqual(pool["state"], "partial")
            self.assertEqual(len(pool["inactive"]), 4)
            for m, reason in zip(pool["inactive"], ["失效", "撤销", "未到", "原公告否决"]):
                self.assertFalse(m["active"])
                self.assertIn(reason, " ".join(m["reasons"]))
        session["rows"][0]["valid_until"] = CUT
        self.assertEqual(projected(*data)["二进三"]["members"], [])
        self.assertEqual(projected(run, None, packets)["连板接力"]["state"], "missing")

    def test_mixed_future_duplicate_and_contradictory_archive_rejected(self):
        run, session, packets = sample(2)
        for change in ({"level": 3, "target_level": 4, "market_height": 3}, {"market_height": True},
                       {"target_level": True}, {"sector": "不匹配"}, {"selected": True}, {"reasons": []},
                       {"entity_id": "SH:stock:990002"}, {"batch_id": "another"}, {"archive": "first"},
                       {"known_at": stamp("16:05")}, {"revoked_at": stamp("16:05")}, {"valid_until": SOURCE,
                                                                                     "valid_from": SOURCE}):
            changed = packets[0] | {"payload": packets[0]["payload"] | change}
            with self.subTest(change=change), self.assertRaises(ValueError):
                projected(run, session, [changed])
        with self.assertRaises(ValueError):
            projected(run, session, packets * 2)
        with self.assertRaises(ValueError):
            projected(run, session, [packets[0] | {"received_time": stamp("16:01")}])
        session["rows"][0]["relay"]["sector_streak"] = 3
        with self.assertRaises(ValueError):
            projected(run, session, packets)


class PreModelFilter(TestCase):
    def test_original_screen_does_not_create_candidate(self):
        bars = candles(25)
        row = analyzed(bars)
        def check():
            return scan_prefilter(row, bars, {"float_cap_cny": 5_000_000_000},
                                  trade_date=DAY, as_of=CUT)["hit"]
        self.assertTrue(check())
        self.assertEqual(projected(batch(row), None, [])["全市场扫描"]["state"], "not_run")
        bars[-21].update(close="9.3", low="9.3")
        self.assertTrue(check())
        bars[-20].update(close="9.3", low="9.3")
        self.assertFalse(check())
        bars[-20].update(close="10")
        row["price"] = "10.95"
        bars[-1].update(close="10.95", high="10.95")
        self.assertFalse(check())
        bars[-1]["limit_pct"] = None
        self.assertIsNone(check())

    def test_only_original_model_values_can_be_sorted_and_ties_stay_stable(self):
        results = [dict(signal_id=name, probability=p, base_rate=base) for name, p, base in
                   (("a", ".2", ".1"), ("b", ".3", ".2"), ("c", ".3", ".2"), ("d", ".15", ".01"))]
        self.assertEqual(scan_order(results), ["d", "b", "c", "a"])
        for extra in ({"probability": True}, {"base_rate": None}, {"probability": "1.001"}, {"signal_id": "b"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                scan_order([results[0] | extra, *results[1:]])
