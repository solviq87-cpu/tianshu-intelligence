"""Synthetic candidate archives only."""

from copy import deepcopy
from decimal import Decimal
from unittest import TestCase

from tianshu.pools import _member
from tianshu.system_picks import system_picks_projection


DAY = "2026-12-29"
NAME = "系统精选"


def at(hm):
    return f"{DAY}T{hm}:00+08:00"


def listed(items):
    return dict(count=len(items), items=items)


def fixture(*scores):
    # A synthetic universe with a scored but unpublished and an excluded row.
    rows, stages, picks = [], [], []
    for i in range(len(scores)+2):
        key = f"SH:stock:99{i:04d}"
        name = f"样本{i}"
        rows.append(dict(entity_id=key, signal_id=f"sig{i}", name=name, price="10", source_time=at("15:00"),
                         status="observe", reasons=["原观察"], score=100-i))
        stage = "published" if i < len(scores) else "scored" if i == len(scores) else "excluded"
        ref = f"synthetic-{i}"
        stages.append(dict(entity_id=key, stage=stage, evidence_ref=ref))
        if stage == "published":
            picks.append(dict(entity_id=key, name=name, trade_date=DAY, price_cny=10, quote_at=at("15:00"),
                              known_at=at("15:10"), evidence_ref=ref, score=scores[i], paths=["高换手"],
                              can_open=True, risk_blocked=False, source_confirmed=True, tradable=True,
                              evidence_complete=True))
    run = dict(mode="synthetic", trade_date=DAY, batch_id="batch", as_of=at("16:00"), rows=rows,
               breadth=dict(universe_size=len(rows), qualified_observed=len(rows)))
    base = dict(entity_id="CN:market:A", mode="synthetic", trade_date=DAY, batch_id="batch", upstream="sample",
                evidence_ref="sample", known_at=at("15:40"), universe_count=len(rows), observed_count=len(rows),
                current_seals=listed([]))

    def archive(**fields):
        return dict(schema_version=0, entity_id="CN:market:A", quality="available", source="synthetic",
                    source_time=at("15:20"), received_time=at("15:30"), payload=dict(base, **fields))

    ordered = picks[::-1]
    short = archive(previous_date="2026-12-28", previous_seals=listed([]), preselection=None, limit_down_count=0,
                    candidates=listed([dict(entity_id=i["entity_id"], streak=0) for i in ordered]))
    return run, archive(stages=listed(stages), candidates=listed(ordered)), short


def selected(run, packet, short=None):
    data, meta = system_picks_projection(run, packet, shortline=short, member=_member)
    rows, gaps = data[NAME]
    return [row["signal_id"] for row in rows], gaps, rows, meta[NAME].get("inactive", [])


class SystemPicks(TestCase):
    def test_original_score_and_code_win_over_publication_and_daily_score(self):
        data = fixture(45, Decimal("80.1"), 80, Decimal("80.1"), 95)
        before = deepcopy(data)
        ids, gaps, picks, _ = selected(*data)
        self.assertEqual(data, before)
        self.assertEqual((ids, gaps), (["sig4", "sig1", "sig3"], 0))
        self.assertTrue(all(not item["formal"] and item["status"] == "observe" for item in picks))
        self.assertIn("原终选综合分 80.1", picks[1]["reasons"])
        self.assertIn("高换手", picks[1]["reasons"])
        # The current local hard veto never grants a new slot to number four.
        data[0]["rows"][1].update(status="blocked", reasons=["公告硬风险"])
        ids, _, _, inactive = selected(*data)
        self.assertEqual(ids, ["sig4", "sig3"])
        self.assertIn("公告硬风险", inactive[0]["reasons"])

    def test_proved_source_veto_is_applied_before_ranking_unknown_is_missing(self):
        for key in ("can_open", "source_confirmed", "tradable", "evidence_complete", "risk_blocked", "paths"):
            data = fixture(0, 40, 50, 80)
            candidate = data[1]["payload"]["candidates"]["items"][0]
            candidate[key] = [] if key == "paths" else key == "risk_blocked"
            with self.subTest(key=key):
                self.assertEqual(selected(*data)[0], ["sig2", "sig1", "sig0"])
                candidate[key] = None
                self.assertEqual(selected(*data)[:2], ([], 6))
        run, packet, short = fixture(90)
        for name in ("*ST样本", "ＤＲ*ST样本"):
            packet["payload"]["candidates"]["items"][0]["name"] = run["rows"][0]["name"] = name
            self.assertEqual(selected(run, packet, short)[:2], ([], 0))

    def test_only_a_reconciled_zero_is_zero(self):
        run, packet, short = fixture()
        self.assertEqual(system_picks_projection(run, None, member=_member), ({}, {}))
        self.assertEqual(selected(run, packet, short)[:2], ([], 0))
        for changes in ({"candidates": None}, {"stages": None}, {"stages": listed([])}, {"observed_count": 1}):
            changed = packet | {"payload": packet["payload"] | changes}
            self.assertEqual(selected(run, changed, short)[:2], ([], 2))
        self.assertEqual(selected(run | {"breadth": None}, packet)[:2], ([], 2))
        packet["payload"]["stages"]["items"][0]["stage"] = "missing"
        self.assertEqual(selected(run, packet)[:2], ([], 2))

    def test_do_not_reconcile_another_security_order_or_preselection(self):
        run, packet, short = fixture(81, 90, 50)
        original = short["payload"]["candidates"]
        short["payload"].update(preselection=original, candidates=None)
        self.assertEqual(selected(run, packet, short)[:2], ([], 5))
        short["payload"]["candidates"] = listed(original["items"][::-1])
        with self.assertRaises(ValueError):
            selected(run, packet, short)
        short["payload"]["candidates"] = original
        original["items"][0]["entity_id"] = run["rows"][-1]["entity_id"]
        with self.assertRaises(ValueError):
            selected(run, packet, short)

    def test_no_cross_date_score_substitution_or_qualification_spoofing(self):
        data = fixture(72, 68)
        for change in (dict(name="异股"), dict(trade_date="2026-12-28"), dict(evidence_ref="synthetic-0"),
                       dict(quote_at=at("15:01")), dict(known_at=at("15:21")), dict(price_cny=11),
                       dict(score=Decimal("90.01")), dict(paths=["五策略组合"]), dict(qualified=True),
                       dict(can_open=1), dict(risk_blocked=0), dict(score=True)):
            run, packet, _ = deepcopy(data)
            packet["payload"]["candidates"]["items"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                selected(run, packet)
        data[1]["payload"]["stages"]["items"][0]["stage"] = "scored"
        with self.assertRaises(ValueError):
            selected(*data)
