"""Only synthetic market archives. No feed, owner data or notification."""

from copy import deepcopy
from unittest import TestCase

from tianshu.catchup import catchup_projection
from tianshu.pools import _member
from tianshu.preseal import preseal_projection
from tianshu.shortline import shortline_projection


_DAY, _PREVIOUS = "2026-12-29", "2026-12-28"
_SHORT, _ALERT, _CATCH = "短线信号", "封板前哨", "补涨链"


def stamp(hm):
    return f"{_DAY}T{hm}:00+08:00"


def stock(i):
    return f"SH:stock:99{i:04d}"


def listed(items):
    return {"count": len(items), "items": items}


def level(i, height):
    return {"entity_id": stock(i), "streak": height}


def sample(size, sealed, **extra):
    rows = []
    for i in range(size):
        c = "11" if i in sealed else "10.2"
        rows.append(dict(entity_id=stock(i), signal_id=f"s{i}", status="observe", reasons=["观察"],
                         name=f"合成证券{i}", sector="示例板块", price=c, prior="10", amount="10000000",
                         bar=dict(high=c, upper_limit="11")))
    run = dict(mode="synthetic", batch_id="sample", trade_date=_DAY, as_of=stamp("16:00"), rows=rows)
    payload = dict(mode="synthetic", batch_id="sample", trade_date=_DAY, upstream="sample",
                   entity_id="CN:market:A", evidence_ref="synthetic-archive", known_at=stamp("15:40"),
                   universe_count=size, observed_count=size, current_seals=listed([stock(i) for i in sealed]), **extra)
    packet = dict(schema_version=0, entity_id="CN:market:A", source="synthetic", quality="available",
                  source_time=stamp("15:20"), received_time=stamp("15:30"), payload=payload)
    return run, packet


def short(size=14):
    return sample(size, [0], previous_date=_PREVIOUS, previous_seals=listed([stock(i) for i in range(4)]),
                  limit_down_count=None, candidates=listed([level(i, 3 if i == 0 else 0) for i in range(size)]),
                  preselection=None)


def project(run, packet, name=_SHORT, day=_PREVIOUS):
    if name == _SHORT:
        result, meta = shortline_projection(run, packet, previous_day=day, member=_member)
    else:
        fn = preseal_projection if name == _ALERT else catchup_projection
        result, meta = fn(run, packet, member=_member)
    members, missing = result[name]
    return [m["signal_id"] for m in members], missing, meta[name]


class Shortline(TestCase):
    def test_labeled_warning_stock_retains_the_original_slot_but_is_not_active(self):
        run, packet = short()
        run["rows"][1]["name"] = "ＤＲ*ST样本"
        ids, gaps, details = project(run, packet)
        self.assertEqual((ids, gaps), ([f"s{i}" for i in range(2, 11)], 0))
        blocked, = details["inactive"]
        self.assertEqual((blocked["signal_id"], blocked["active"]), ("s1", False))
        self.assertEqual(run["rows"][1]["status"], "observe")

    def test_filter_before_ten_preserves_rank_and_does_not_fill_risk_vacancy(self):
        run, packet = short()
        run["rows"][1].update(status="blocked", reasons=["测试风险"])
        before = deepcopy((run, packet))
        ids, gaps, details = project(run, packet)
        self.assertEqual(before, (run, packet))
        self.assertEqual((details["stage"], gaps), ("亢奋期", 0))
        self.assertEqual(ids, [f"s{i}" for i in range(2, 11)])
        self.assertEqual(details["inactive"][0]["status"], "blocked")
        self.assertIn("测试风险", details["inactive"][0]["reasons"])
        packet["payload"]["candidates"]["items"][0]["streak"] = 2
        self.assertEqual(project(run, packet)[0][0], "s0")
        packet["payload"]["candidates"]["items"][0]["streak"] = 3
        for size, stage in [(10, "修复期"), (11, "冰点期")]:
            packet["payload"]["previous_seals"] = listed([stock(i) for i in range(size)])
            ids, _, details = project(run, packet)
            self.assertEqual(details["stage"], stage)
            self.assertEqual(ids[0], "s0")

    def test_proven_zero_differs_from_missing_and_requires_real_fallback(self):
        run, packet = short(22)
        p = packet["payload"]
        p["candidates"] = listed([])
        self.assertEqual(project(run, packet)[1], 22)
        p["preselection"] = listed([level(4, 0), level(3, 0)])
        self.assertEqual(project(run, packet)[0], ["s4", "s3"])
        p["candidates"] = None
        self.assertEqual(project(run, packet)[:2], ([], 22))
        p.update(candidates=listed([]), previous_seals=listed([]))
        self.assertEqual(project(run, packet)[1], 22)
        p["limit_down_count"] = 20
        self.assertEqual(project(run, packet)[2]["stage"], "冰点/退潮")
        p.update(limit_down_count=19, preselection=listed([]))
        ids, gaps, details = project(run, packet)
        self.assertEqual((ids, gaps, details["stage"]), ([], 0, "震荡/观察"))

    def test_refuse_unproven_calendar_incomplete_wrong_or_future_inputs(self):
        run, packet = short()
        self.assertEqual(project(run, packet, day=None)[1], 14)
        self.assertEqual(shortline_projection(run, None, previous_day=_PREVIOUS, member=_member), ({}, {}))
        for change in ({"current_seals": None}, {"previous_seals": None}, {"universe_count": 15},
                       {"candidates": {"count": 1, "items": []}}, {"candidates": listed([level(1, None)])}):
            self.assertEqual(project(run, packet | {"payload": packet["payload"] | change})[:2], ([], 14))
        with self.assertRaises(ValueError):
            project(run | {"rotation_evidence": {"previous_streaks": {stock(0): 1}}}, packet)
        self.assertEqual(project(run | {"breadth": {"universe_size": 100}}, packet)[1], 14)
        for change in ({"known_at": stamp("16:01")}, {"mode": "daily"}, {"batch_id": "other"},
                       {"previous_date": "2026-12-25"}, {"previous_seals": listed([stock(0)] * 2)},
                       {"candidates": listed([level(0, 1)])}, {"current_seals": listed([])},
                       {"candidates": listed([level(0, 2), level(0, 3)])}, {"observed_count": True},
                       {"candidates": listed([level(15, 0)])}, {"candidates": listed([level(1, 0) | {"pick": 1}])}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                project(run, packet | {"payload": packet["payload"] | change})


def event(i, kind, at, known=None):
    return dict(entity_id=stock(i), kind=kind, at=stamp(at), known_at=stamp(known or at))


class Preseal(TestCase):
    def test_distinct_preseal_denominator_includes_only_proven_early_detection(self):
        events = [
            event(0, "auction", "09:25"), event(0, "rush", "09:40"), event(0, "seal", "10:00"),
            event(1, "seal", "14:00"), event(1, "rush", "10:00"), event(1, "seal", "10:00"),
            event(2, "surge", "09:40", "10:01"), event(2, "seal", "10:00"),
            event(3, "seal", "10:00"), event(3, "surge", "09:58"), event(3, "rush", "09:59"),
            event(4, "rush", "10:00"), event(5, "auction", "09:25"),
        ]
        run, packet = sample(6, [0, 1, 2, 3], events=listed(events))
        ids, gaps, details = project(run, packet, _ALERT)
        self.assertEqual((gaps, details["warned_count"], details["sealed_count"]), (0, 2, 4))
        self.assertEqual(ids, ["s0", "s1", "s2", "s3", "s4"])
        packet["payload"]["events"] = None
        self.assertEqual(project(run, packet, _ALERT)[:2], ([], 6))

    def test_no_denominator_contradictions_and_backdated_auction(self):
        run, packet = sample(2, [], events=listed([]))
        self.assertIn("无可计算比例", project(run, packet, _ALERT)[2]["reason"])
        for events in ([event(0, "auction", "09:25", "11:00")], [event(0, "seal", "09:40")],
                       [event(0, "surge", "15:21")], [event(1, "rush", "10:00")] * 2,
                       [event(0, "manual", "10:00")], [event(2, "surge", "09:30")],
                       [event(0, "seal", "12:01")], [event(1, "rush", "15:03")]):
            packet["payload"]["events"] = listed(events)
            with self.subTest(events=events), self.assertRaises(ValueError):
                project(run, packet, _ALERT)


def group(name, leaders, ids):
    members = [dict(entity_id=stock(i), main_inflow_cny=100000, main_pct=1, float_cap_cny=3_500_000_000)
               for i in ids]
    return dict(name=name, main_inflow_cny=1000000, seals=listed(leaders), members=listed(members))


class Catchup(TestCase):
    def test_leader_tie_break_by_amount_and_cap_exception(self):
        g = group("示例板块", [level(0, 2), level(1, 2)], range(6))
        run, packet = sample(6, [0, 1], sectors=listed([g]))
        run["rows"][1]["amount"] = "20000000"
        run["rows"][2].update(price="9.90", status="blocked")
        run["rows"][3].update(price="10.90")
        run["rows"][4].update(price="10.91")
        g["members"]["items"][5].update(float_cap_cny=3_499_999_999)
        before = deepcopy((run, packet))
        ids, gaps, details = project(run, packet, _CATCH)
        self.assertEqual((run, packet), before)
        self.assertEqual((ids, gaps), (["s5", "s3"], 0))
        item = details["inactive"][0]
        self.assertIn("合成证券1（SH 990001）", item["reasons"][0])
        self.assertIn("60", item["reasons"][1])
        self.assertFalse(item["formal"])
        for s in g["seals"]["items"]:
            s["streak"] = 1
        self.assertEqual(project(run, packet, _CATCH)[0], ["s3"])

    def test_equal_leaders_preserve_height_and_score_without_assigning_identity(self):
        g = group("示例板块", [level(0, 2), level(1, 2)], range(3))
        run, packet = sample(3, [0, 1], sectors=listed([g]))
        for _ in range(2):
            result, _ = catchup_projection(run, packet, member=_member)
            item, = result[_CATCH][0]
            self.assertEqual(item["signal_id"], "s2")
            self.assertIn("最高 2 板，同高同额，龙头待核", item["reasons"][0])
            self.assertNotIn("合成证券", item["reasons"][0])
            g["seals"]["items"].reverse()

    def test_preserve_eight_ten_and_twelve_cuts_without_backfill(self):
        groups = [group(f"板块{i}", [level(12*i, 1)], range(12*i, 12*i+12)) for i in range(9)]
        run, packet = sample(108, range(0, 108, 12), sectors=listed(groups))
        for i, row in enumerate(run["rows"]):
            row.update(sector=f"板块{i//12}")
        # Last member of sector 0 would have beaten the others by points, but
        # did not pass its top-ten cash-flow cut. Sector 8 also missed a tie.
        for i in (11, 107):
            run["rows"][i]["amount"] = "1250000"
            groups[i//12]["members"]["items"][i%12]["main_pct"] = 8
        groups[8]["members"]["items"][1].update(main_pct=8, main_inflow_cny=800000)
        groups[0]["members"]["items"][1]["float_cap_cny"] = 3_499_999_999
        self.assertEqual(project(run, packet, _CATCH)[0],
                         [f"s{i}" for i in [*range(2, 11), 13, 14, 15]])

    def test_missing_inputs_and_cross_member_mismatch_are_not_zero_hits(self):
        g = group("示例板块", [level(0, 1)], range(3))
        run, packet = sample(3, [0], sectors=listed([g]))
        fields = g["members"]["items"][1]
        fields["main_pct"] = None
        self.assertEqual(project(run, packet, _CATCH)[:2], ([], 3))
        fields.update(main_pct=1)
        g["members"]["count"] = 4
        self.assertEqual(project(run, packet, _CATCH)[:2], ([], 3))
        g["members"]["count"] = 3
        for change in ({"main_pct": -1}, {"entity_id": stock(2)}, {"entity_id": stock(7)}):
            g["members"]["items"][1] = fields | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                project(run, packet, _CATCH)
