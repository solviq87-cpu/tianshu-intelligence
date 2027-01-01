"""Isolated, fictitious market cohorts. These are not measured market results."""

from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
from unittest import TestCase

from tianshu.rotation import rotation, rotation_evidence


A, B, C = "SH:stock:609999", "SZ:stock:009997", "SZ:stock:009998"
D, E, F, G = ("SH:stock:60999" + str(n) for n in range(4, 8))


def snapshot(today=True):
    day, prev = ("2026-07-07", "2026-07-06") if today else ("2026-07-06", "2026-07-03")
    at = day + "T15:00:00+08:00"
    values = [("11", "12.1", 500), ("11", "10.5", 750), ("9", "9.2", 1000)] if today else [
        ("10", "11", 1000), ("10", "11", 1500), ("10", "9", 2000)]
    rows = []
    for entity, (prior, close, volume) in zip((A, B, C), values):
        upper = str(Decimal(prior) * Decimal("1.1"))
        rows.append(dict(entity_id=entity, name="合成" + entity[-6:], sector="甲组" if entity in (A, B) else "乙组",
                         prior=prior, price=close, amount=str(Decimal(close) * volume), status="observe",
                         risk=[["市场", "clear", "原市场审查"]], bar=dict(
                             volume=str(volume), high=upper if entity in (A, B) else close, close=close,
                             upper_limit=upper, lower_limit=str(Decimal(prior) * Decimal(".9")))))
    run = dict(mode="synthetic", trade_date=day, as_of=at, batch_id="sample", rows=rows,
               breadth=dict(universe_size=3, qualified_observed=3, qualified_up=2, qualified_down=1,
                            qualified_flat=0),
               context=dict(sector_sizes={"甲组": 2, "乙组": 1}, membership_at=at,
                            indexes=[dict(name="宽基", close="101" if today else "100",
                                          prior="100" if today else "101"),
                                     dict(name="大盘", close="102", prior="100"),
                                     dict(name="小盘", close="99", prior="100")]))
    packet = dict(entity_id="CN:market:A", batch_id="sample", trade_date=day, known_at=at,
                  upstream="fixture-private-upstream", evidence_ref="fixture-private-proof",
                  previous_trade_date=prev, previous_streaks={A: int(today), B: int(today), C: 0},
                  index_roles={"trend": "宽基", "large": "大盘", "small": "小盘"},
                  memberships=[dict(kind="concept", name="合成题材", effective_at=at, known_at=at,
                                    members=[A, B], size=2, mainline=dict(state="active", basis="当日题材记录"))],
                  roles=[dict(kind="concept", name="合成题材", entity_id=B, role="中军", basis="原角色收盘核验")],
                  flows=[dict(scope="concept", name="合成题材", net_cny=-1000, estimated=True, basis="原估算口径")],
                  etfs=[dict(code="999998", name="合成基金", amount_cny=9999, net_cny=None,
                             estimated=False, basis="仅有交易额")])
    return run, packet


def reviewed(today=True):
    run, packet = snapshot(today)
    run["rotation_evidence"] = rotation_evidence(packet, run)
    return run


def concept(result):
    return next(s for s in result["sectors"] if s["kind"] == "concept")


def linkage_fixture(fading=False):
    """Three consecutive synthetic closes. Neither labels nor a mainline are supplied."""
    codes = (A, B, C, D, E, F, G)
    prior, streaks = [Decimal("10")] * len(codes), {e: int(e == A) for e in codes}
    chain = []
    for day, prev, closes, volumes, net in (
        ("2026-07-06", "2026-07-03", "11 11 10.5 10.4 9.9 11 9.1", [6, 3, 5, 2, 1, 4, 7], 1000),
        ("2026-07-07", "2026-07-06", "12.1 12.1 11.55 11.44 10.69 10.45 8.29", [9, 8, 7, 5, 4, 3, 2], 3000),
        ("2026-07-08", "2026-07-07", "11.6 11.4 10.7 11.5 10.8 9.8 9", [8, 7, 6, 5, 3, 2, 1], -2000),
    ):
        at = day + "T15:00:00+08:00"
        close = list(map(Decimal, closes.split()))
        rows = []
        for entity, base, price, lots in zip(codes, prior, close, volumes):
            volume = lots * 1_000_000
            rows.append(dict(entity_id=entity, name="合成" + entity[-6:], source_time=at, received_time=at,
                             sector="甲组" if entity != G else "乙组", prior=str(base), price=str(price),
                             amount=str(price * volume), status="observe",
                             risk=[[label, "clear", "合成核验"] for label in ("市场", "板块", "公告")],
                             bar=dict(volume=str(volume), high=str(price), close=str(price),
                                      open=str(price), low=str(price),
                                      upper_limit=str(round(base * Decimal("1.1"), 2)),
                                      lower_limit=str(round(base * Decimal(".9"), 2)))))
        up = sum(c > p for c, p in zip(close, prior))
        stock_net = {e: 100 if c > p else -100 for e, p, c in zip(codes, prior, close)}
        stock_net[A] = net - sum(stock_net[e] for e in (B, C, D, E, F))
        run = dict(mode="synthetic", trade_date=day, as_of=at, batch_id="sample", rows=rows,
                   breadth=dict(universe_size=7, qualified_observed=7, qualified_up=up,
                                qualified_down=7-up, qualified_flat=0),
                   context=dict(sector_sizes={"甲组": 6, "乙组": 1}, membership_at=at))
        packet = dict(entity_id="CN:market:A", batch_id="sample", trade_date=day, known_at=at,
                      upstream="fixture-private-upstream", evidence_ref="fixture-private-proof",
                      previous_trade_date=prev, previous_streaks=streaks, index_roles={}, roles=[], etfs=[],
                      memberships=[dict(kind="concept", name="合成题材", members=list(codes[:-1]), size=6,
                                        known_at=at, effective_at=at, mainline=None)],
                      flows=[dict(scope="concept", name="合成题材", net_cny=net, estimated=False, basis="合成净额")]
                      + [dict(scope="stock", name=e, net_cny=stock_net[e],
                              estimated=False, basis="合成净额") for e in codes])
        run["rotation_evidence"] = rotation_evidence(packet, run) | dict(
            source="合成日线", source_time=at, received_time=at)
        chain.append(run)
        prior = close
        streaks = {r["entity_id"]: streaks[r["entity_id"]] + 1
                   if Decimal(r["price"]) == Decimal(r["bar"]["upper_limit"]) else 0 for r in rows}
    return (chain[2], chain[1]) if fading else (chain[1], chain[0])


def analyzed_linkage(run, *, daily=False, switch=None):
    """Submit the same facts through the actual synthetic daily importer."""
    from tests.test_workbench import fixture
    from tianshu.pipeline import analyze
    data, ref, permit = fixture("daily" if daily else "synthetic", day=run["trade_date"])
    source = ref["source"] if daily else "synthetic"
    ref.update(source=source, closes={}, reference_closes={})
    observation = data["observations"].pop()
    stock = data["evidence"].pop()
    if daily:
        data["market"]["scores"].pop("breadthScore")
        permit["sources"].extend(["unit-feed", "unit-venue"])
        permit["valid_until"] = "2026-07-10T16:00:00+08:00"
        securities = permit["master"]["securities"]
        security = securities.pop(stock["entity_id"])
    else:
        data["market"].pop("scores")

    def packet(e, **facts):
        return dict(schema_version=0, entity_id=e, source="unit-feed" if daily else "合成日线", quality="available",
                    source_time=ref["session_close"], received_time=ref["as_of"], payload=dict(
                        entity_id=e, trade_date=run["trade_date"], batch_id=ref["batch_id"],
                        upstream="unit-venue" if daily else "合成上游", evidence_ref="private-rotation",
                        known_at=ref["as_of"], **facts))

    rotation_input = deepcopy(run["rotation_evidence"])
    for key in ("known_at", "source", "source_time", "received_time"):
        rotation_input.pop(key)
    for flow in rotation_input["flows"]:
        flow["net_cny"] = Decimal(flow["net_cny"])
    data["market"].update(rotation=packet("CN:market:A", **rotation_input),
                          breadth=packet("CN:market:A", **run["breadth"]),
                          context=packet("CN:market:A", indexes=[], **run["context"]))
    for row in run["rows"]:
        e = row["entity_id"]
        price, prior = Decimal(row["price"]), Decimal(row["prior"])
        ref["closes"][e], ref["reference_closes"][e] = price, prior
        quote = observation["payload"] | dict(entity_id=e, close_cny_unadjusted=price, reference_close_cny=prior)
        data["observations"].append(observation | dict(entity_id=e, source=source, payload=quote))
        if daily:
            securities[e] = dict(security, name=row["name"], sector=row["sector"])
        bar = {k: int(v) if k == "volume" else Decimal(v) for k, v in row["bar"].items()}
        record = packet(e, price_basis="unadjusted", currency="CNY", volume_unit="share", **bar)
        data["evidence"].append(stock | dict(entity_id=e, name=row["name"], sector=row["sector"],
                                              amount=Decimal(row["amount"]), bar=record))
    if daily:
        from datetime import timedelta
        if switch:
            permit["sources"].append("unit-other-venue")
            changed = data["evidence"][0]["bar"] if switch == "bar" else data["market"][switch]
            changed["payload"]["upstream"] = "unit-other-venue"
        tomorrow = (datetime.fromisoformat(ref["as_of"]).date() + timedelta(days=1)).isoformat()
        data["market"]["next_session"] = packet("CN:market:A",
            calendar=[dict(trade_date=tomorrow, is_open=True)],
            securities={k: dict(name=s["name"], trade_date=tomorrow, tradable=True, is_st=False)
                        for k, s in securities.items()})
    return analyze(data, ref, datetime.fromisoformat(ref["as_of"]), permit if daily else None)


def combined_fixture():
    from tests.test_chart_evidence import chart_evidence_fixture
    data, ref, scope = chart_evidence_fixture()
    context = data["market"]["context"]
    entity = data["evidence"][0]["entity_id"]
    packet = deepcopy(context)
    body = packet["payload"]
    for field in ("sector_sizes", "membership_at", "indexes"):
        body.pop(field)
    body.update(previous_trade_date=None, previous_streaks={}, index_roles=dict(trend="合成指数"),
                roles=[], memberships=[dict(kind="concept", name="合成主题", size=1, members=[entity],
                    effective_at=ref["session_close"], known_at=ref["as_of"], mainline=None)],
                flows=[dict(scope="stock", name=entity, net_cny=98000, estimated=True, basis="合成估算口径")],
                etfs=[dict(name="示例基金", code="999998", amount_cny=12345, net_cny=None, estimated=False,
                           basis="只有交易额")])
    data["market"]["rotation"] = packet
    return data, ref, scope


class RotationTests(TestCase):
    def test_late_backfill_and_permission_at_capture_do_not_rewrite_the_original_sector_view(self):
        from datetime import timedelta
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tianshu.archive import save
        from tianshu.chart_reader import read_chart
        from tianshu.review import public_reviews
        folder = Path(self.enterContext(TemporaryDirectory()))
        for case in ("in-order", "backfill", "expired", "rotation", "context", "breadth", "bar"):
            with self.subTest(case=case):
                db = folder / (case + ".sqlite")
                switch = case if case in ("rotation", "context", "breadth", "bar") else None
                newer, older = linkage_fixture(fading=True)
                current = analyzed_linkage(newer, daily=True, switch=switch)
                previous = analyzed_linkage(older, daily=True)
                now = datetime.fromisoformat(current["as_of"]) + timedelta(minutes=2)
                row = current["rows"][0]
                def compare():
                    view = read_chart(db, now, False, row["signal_id"], row["snapshot_id"], sectors=True)
                    report = public_reviews(db, now, False)[0]["linkage"]
                    self.assertEqual(view["market"], report["market"])
                    self.assertEqual(concept(view)["flow_change_cny"], concept(report)["flow_change_cny"])
                    for private in ("unit-other-venue", "_stock_series", "_market_series"):
                        self.assertNotIn(private, json.dumps([view, report]))
                    return view

                if case == "expired":
                    previous["authorization_until"] = now.isoformat()
                if case != "backfill":
                    save(db, previous, datetime.fromisoformat(previous["as_of"]))
                save(db, current, now)
                original = compare()
                if case == "backfill":
                    save(db, previous, now)
                    self.assertEqual(compare(), original)
                if case == "in-order":
                    self.assertEqual(concept(original)["flow_change_cny"], "-5000")
                    self.assertEqual(concept(original)["leadership"], "fading")
                else:
                    self.assertIsNone(concept(original)["flow_change_cny"])
                    self.assertIsNone(concept(original)["leadership"])
                    self.assertIsNone(original["market"]["volume_change_pct"])

    def test_promotion_from_full_price_cohorts_does_not_invent_streak_levels(self):
        for fading, expected in ((False, "+66.67"), (True, "+0.00")):
            current, previous = linkage_fixture(fading)
            for batch in (current, previous):
                batch["rotation_evidence"]["previous_streaks"] = {}
            view = rotation(current, [previous])
            market = view["market"]
            self.assertEqual(market["promotion_pct"], expected)
            self.assertEqual(market["ladder"], [])
            self.assertEqual(market["height"], 0 if fading else None)
            self.assertFalse(view["focus"])
            del previous["rows"][0]["bar"]["upper_limit"]
            self.assertIsNone(rotation(current, [previous])["market"]["promotion_pct"])

    def test_incomparable_reference_or_factor_does_not_promote_the_affected_leader(self):
        for case in ("reference", "factor", "split"):
            current, previous = linkage_fixture()
            first, second = previous["rows"][0], current["rows"][0]
            first["adjustment"] = dict(series="original", factor="1", action="none",
                                       previous_trade_date="2026-07-03")
            second["adjustment"] = dict(series="original", factor="1" if case == "reference" else "2",
                                        action="split" if case == "split" else "none",
                                        previous_trade_date=previous["trade_date"])
            if case != "factor":
                second.update(prior="5.5", price="6.05")
                second["bar"].update(open="6.05", high="6.05", low="6.05", close="6.05",
                                     upper_limit="6.05", lower_limit="4.95", volume="18000000")
            result = rotation(current, [previous])
            self.assertFalse(result["focus"])
            self.assertEqual(result["market"]["sealed"], 4)
            for key in ("volume_change_pct", "previous_sealed_return_pct", "promotion_pct", "height"):
                self.assertIsNone(result["market"][key])
            sector = concept(result)
            self.assertIsNone(sector["volume_change_pct"])
            self.assertFalse(sector["observed_roles"])
            self.assertIsNone(sector["leadership"])

    def test_excess_flows_are_unusable_in_both_the_leader_and_source_views(self):
        current, previous = linkage_fixture()
        flows = current["rotation_evidence"]["flows"]
        amounts = [Decimal(row["amount"]) for row in current["rows"]]
        flows[0]["net_cny"] = str(sum(amounts[:6]) + 1)
        flows[1]["net_cny"] = str(-amounts[0] - 1)
        flows.append(dict(name="CN:market:A", scope="market", net_cny=str(sum(amounts) + 1),
                          estimated=True, basis="合成估计"))
        original = deepcopy(current)
        view = rotation(current, [previous])
        self.assertEqual(original, current)
        self.assertEqual({f["name"] for f in view["flows"] if f.get("conflict") and f["net_cny"] is None},
                         {"合成题材", A, "CN:market:A"})
        self.assertIsNone(concept(view)["net_cny"])
        self.assertFalse(view["focus"])
        flows[0]["net_cny"] = str(sum(amounts[:6]))
        self.assertEqual(concept(rotation(current, [previous]))["net_cny"], flows[0]["net_cny"])

    def test_focus_expires_with_the_earliest_daily_basis(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tianshu.archive import save
        from tianshu.operations import _read
        from tianshu.review import market_watch, public_reviews
        db = Path(self.enterContext(TemporaryDirectory())) / "basis.sqlite"
        active, early = linkage_fixture()
        expiry = datetime.fromisoformat("2026-07-08T10:00:00+08:00")
        for item in (early, active):
            run = analyzed_linkage(item, daily=True)
            if item is early:
                run["authorization_until"] = expiry.isoformat()
            now = datetime.fromisoformat(run["as_of"])
            save(db, run, now)
        stock = dict(name="合成609999", sector="甲组", reference_close_cny=Decimal("12.1"),
                     tradable=True, is_st=False, trade_status="active")
        before = expiry.replace(minute=0, hour=9, second=59)
        with _read(db) as con:
            self.assertEqual(market_watch(con, before, {A: stock}, with_deadline=True), ({A}, expiry))
            self.assertEqual(market_watch(con, expiry, {A: stock}, with_deadline=True), (set(), None))
        self.assertIn(A, public_reviews(db, expiry, False)[0]["linkage"]["focus"])

    def test_conflicting_close_does_not_reserve_a_sector_slot_or_reappear_on_charts(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tests.test_session import DAY, live_batch, packet, ts
        from tianshu.archive import save
        from tianshu.chart_reader import read_chart
        from tianshu.operations import _read
        from tianshu.review import market_watch, public_reviews
        from tianshu.session_store import ingest_session
        from tianshu.web import public_runs
        db = Path(self.enterContext(TemporaryDirectory())) / "disputed.sqlite"
        run = analyzed_linkage(linkage_fixture()[1], daily=True)
        snap, grant, _ = live_batch(run["batch_id"], "15:01:00", packet(A, "15:00:00", "close", 10))
        snap, grant = json.loads(json.dumps([snap, grant]).replace(DAY, run["trade_date"]))
        snap["observations"][0]["payload"]["reference_close_cny"] = 10
        stock = grant["master"]["securities"][A]
        stock.update(name="合成609999", sector="甲组", reference_close_cny=10, limit_down_cny=9, limit_up_cny=11)
        grant["master"]["securities"] = {A: stock}
        snap.update(focus=[], suspected=[])
        ingest_session(db, snap, grant, datetime.fromisoformat(snap["as_of"]))
        save(db, run, datetime.fromisoformat(run["as_of"]))
        now = datetime.fromisoformat(ts("10:00:00"))
        report, = public_reviews(db, now, False)
        original = next(r for r in report["rows"] if r["entity_id"] == A)
        self.assertEqual((original["session_status"], original["candidate"]), ("冲突", False))
        self.assertEqual(report["linkage"]["focus"], [F])
        current = next(r for r in public_runs(db, now, False)[0]["rows"] if r["entity_id"] == A)
        self.assertIn("盘中风险", current["session_warning"])
        result = read_chart(db, now, False, current["signal_id"], current["snapshot_id"], sectors=True)
        self.assertEqual(result["focus"], [F])
        stock.update(reference_close_cny=11, limit_down_cny=10, limit_up_cny=12)
        with _read(db) as con:
            self.assertEqual(market_watch(con, now, {A: stock}, with_deadline=True), (set(), None))

    def test_freeze_tracks_leaders_and_retreat_at_the_original_decision(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tianshu.archive import save
        from tianshu.review import public_reviews
        from tianshu.web import public_runs
        db = Path(self.enterContext(TemporaryDirectory())) / "review.sqlite"
        active, early = linkage_fixture()
        fading, _ = linkage_fixture(fading=True)
        for item in (early, active, fading):
            run = analyzed_linkage(item, daily=True)
            now = datetime.fromisoformat(run["as_of"])
            save(db, run, now)
            if item is active:
                frozen = public_reviews(db, now, False)[0]
                self.assertEqual(frozen["linkage"]["focus"], [A, B, C])
                self.assertEqual(frozen["linkage"]["market"]["previous_sealed_return_pct"], "+5.00")
                self.assertEqual(frozen["linkage"]["market"]["profit_pct"], "+4.87")
        latest, earlier, _ = public_reviews(db, now, False)
        self.assertEqual(earlier["linkage"], frozen["linkage"])
        self.assertEqual(latest["linkage"]["focus"], [])
        security = next(r for r in latest["rows"] if r["entity_id"] == A)
        self.assertEqual(security["status"], "eligible")
        self.assertFalse(security["candidate"])
        self.assertIn("板块联动风险", security["plan"])
        displayed = next(r for r in public_runs(db, now, False)[0]["rows"] if r["entity_id"] == A)
        self.assertEqual(security["sector_warnings"], displayed["sector_warnings"])
        self.assertTrue(any("退潮" in reason for reason in displayed["sector_warnings"]))
        self.assertTrue(any("掉队" in reason for reason in displayed["sector_warnings"]))

    def test_disputed_previous_mainline_cannot_extend_a_run_or_prove_a_retreat(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tianshu.archive import save
        from tianshu.chart_reader import read_chart
        from tianshu.review import public_reviews
        folder = Path(self.enterContext(TemporaryDirectory()))
        for retreat in (False, True):
            with self.subTest(retreat=retreat):
                db = folder / f"conflict-{retreat}.sqlite"
                current, previous = linkage_fixture(fading=retreat)
                previous["rotation_evidence"]["memberships"][0]["mainline"] = dict(
                    state="fading", basis="与合成收盘结果相反")
                for item in (previous, current):
                    run = analyzed_linkage(item, daily=True)
                    now = datetime.fromisoformat(run["as_of"])
                    save(db, run, now)
                latest, older = public_reviews(db, now, False)
                prior = concept(older["linkage"])
                self.assertTrue(prior["mainline_conflict"])
                self.assertEqual(prior["leadership"], "active")
                self.assertEqual(older["linkage"]["focus"], [])
                row = run["rows"][0]
                chart = read_chart(db, now, False, row["signal_id"], row["snapshot_id"], sectors=True)
                self.assertIsNone(concept(chart)["track"][0]["leadership"])
                for view in (chart, latest["linkage"]):
                    group = concept(view)
                    self.assertEqual(group["flow_change_cny"], "-5000" if retreat else "2000")
                    self.assertEqual(group["leadership"], None if retreat else "active")
                    self.assertEqual(group["leading_days"], None if retreat else 1)
                    self.assertEqual(view["focus"], [] if retreat else [A, B, C])
                if retreat:
                    leader = next(r for r in latest["rows"] if r["entity_id"] == A)
                    self.assertFalse(any("退潮" in reason for reason in leader["sector_warnings"]))
                    self.assertTrue(any("掉队" in reason for reason in leader["sector_warnings"]))

    def test_same_close_without_prefilled_labels_has_a_ladder_and_independent_money(self):
        current, previous = linkage_fixture()
        before = deepcopy((current, previous))
        result = rotation(current, [previous])
        self.assertEqual((current, previous), before)
        group, market = concept(result), result["market"]
        self.assertEqual(group["reported_roles"], [])
        self.assertIsNone(group["mainline"])
        self.assertEqual(group["roles"], group["observed_roles"])
        roles = {r["entity_id"]: r["role"] for r in group["observed_roles"]}
        self.assertEqual(roles, {A: "龙头", B: "龙二", C: "中军", D: "跟风", E: "补涨", F: "掉队"})
        self.assertEqual([r["return_rank"] for r in group["roles"]], [1, 1, 1, 1, 5, 6])
        self.assertEqual((group["leadership"], group["leading_days"]), ("active", 2))
        self.assertEqual((group["breadth_pct"], group["concentration_pct"]), ("+83.33", "+41.68"))
        self.assertEqual((group["net_cny"], group["flow_change_cny"]), ("3000", "2000"))
        self.assertEqual((market["profit_pct"], market["previous_sealed_count"],
                          market["previous_sealed_return_pct"]), ("+4.87", 3, "+5.00"))
        self.assertEqual(result["focus"], [A, B, C])
        current["rows"].reverse()
        current["rotation_evidence"]["memberships"][0]["members"].reverse()
        other = rotation(current, [previous])
        self.assertEqual(other["focus"], result["focus"])
        self.assertEqual({r["entity_id"]: r["role"] for r in concept(other)["observed_roles"]}, roles)

    def test_actual_import_and_archive_preserve_the_close_after_a_later_retreat(self):
        from datetime import timezone
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tianshu.archive import save
        from tianshu.chart_reader import read_chart
        now = datetime.now(timezone.utc)
        current, previous = map(analyzed_linkage, linkage_fixture())
        fading = analyzed_linkage(linkage_fixture(fading=True)[0])
        with TemporaryDirectory() as directory:
            db = Path(directory) / "rotation.sqlite"

            def lookup(run):
                row = next(r for r in run["rows"] if r["entity_id"] == A)
                return read_chart(db, now, True, row["signal_id"], row["snapshot_id"], sectors=True)

            save(db, previous, now)
            save(db, current, now)
            view = lookup(current)
            self.assertEqual(view["focus"], [A, B, C])
            self.assertTrue(all(r["status"] == "observe" for r in current["rows"]))
            self.assertNotIn("private-", json.dumps(view, allow_nan=False))
            save(db, fading, now)
            later = lookup(fading)
            self.assertEqual(later["focus"], [])
            self.assertEqual(concept(later)["leadership"], "fading")
            self.assertEqual(concept(later)["flow_change_cny"], "-5000")
            self.assertEqual(lookup(current), view)

    def test_missing_or_tied_measures_incomplete_or_untimed_rosters_never_raise_focus(self):
        current, previous = linkage_fixture()
        for patch in (
            lambda r, e, g: r["rows"][1].update(amount=r["rows"][0]["amount"]),
            lambda r, e, g: r["rows"][0]["bar"].update(volume=r["rows"][1]["bar"]["volume"]),
            lambda r, e, g: r["rows"][2].update(amount=None),
            lambda r, e, g: r["rows"][3]["bar"].pop("upper_limit"),
            lambda r, e, g: r["rows"][0].update(source_time=previous["as_of"]),
            lambda r, e, g: r["rows"][0].update(received_time="2026-07-07T15:00:01+08:00"),
            lambda r, e, g: r["breadth"].update(universe_size=8),
            lambda r, e, g: e.pop("source_time"),
            lambda r, e, g: e.update(source_time="2026-07-07T15:00:01+08:00"),
            lambda r, e, g: e.update(received_time="2026-07-07T15:00:01+08:00"),
            lambda r, e, g: e["previous_streaks"].update({A: 0}),
            lambda r, e, g: g.update(size=7),
            lambda r, e, g: g.update(known_at="2026-07-07T15:00:01+08:00"),
        ):
            run = deepcopy(current)
            evidence = run["rotation_evidence"]
            patch(run, evidence, evidence["memberships"][0])
            with self.subTest(line=patch.__code__.co_firstlineno):
                result = rotation(run, [previous])
                self.assertEqual(result["focus"], [])
                self.assertEqual(concept(result)["observed_roles"], [])

    def test_replay_cannot_backfill_late_ambiguous_or_switched_provenance(self):
        current, previous = map(analyzed_linkage, linkage_fixture())
        later = previous | dict(verified_at="2026-07-07T15:09:00+08:00")
        for invalid in (later, previous | dict(source="另一个来源"),
                        previous | dict(rotation_evidence=previous["rotation_evidence"] | dict(source="另一个来源")),
                        previous | dict(rows=previous["rows"] + [previous["rows"][0]])):
            view = rotation(current, [invalid])
            self.assertEqual(len(view["series"]), 1)
            self.assertIsNone(view["market"]["previous_sealed_return_pct"])
            self.assertIsNone(concept(view)["flow_change_cny"])
        # An unavailable future correction does not hide the original close.
        self.assertEqual(rotation(current, [previous, later]), rotation(current, [previous]))
        for change in (dict(name="同码另名"), dict(quote_source="逐股来源更换")):
            altered = deepcopy(previous)
            next(r for r in altered["rows"] if r["entity_id"] == A).update(change)
            view = rotation(current, [altered])
            self.assertEqual(view["focus"], [])
            self.assertIsNone(view["market"]["promotion_pct"])
            self.assertIsNone(concept(view)["flow_change_cny"])

    def test_estimates_and_external_labels_cannot_create_funds_or_clear_conflicts(self):
        current, previous = linkage_fixture()
        evidence = current["rotation_evidence"]
        flow = evidence["flows"][0]
        flow["estimated"] = True
        evidence["memberships"][0]["mainline"] = dict(state="active", basis="合成标注")
        result = rotation(current, [previous])
        self.assertEqual(result["focus"], [])
        for field in ("net_cny", "flow_change_cny", "leadership"):
            self.assertIsNone(concept(result)[field])
        flow.update(estimated=False, basis="另一个净流口径")
        self.assertIsNone(concept(rotation(current, [previous]))["flow_change_cny"])
        evidence["roles"] = [dict(kind="concept", name="合成题材", entity_id=E, role="龙头", basis="来源标注")]
        conflict = rotation(current, [previous])
        self.assertEqual(set(concept(conflict)["conflicts"]), {A, E})
        self.assertEqual(conflict["focus"], [B, C])
        evidence["memberships"][0]["mainline"]["state"] = "fading"
        conflict = rotation(current, [previous])
        self.assertTrue(concept(conflict)["mainline_conflict"])
        self.assertEqual(conflict["focus"], [])

    def test_risk_or_missing_stock_flow_does_not_promote_a_substitute(self):
        current, previous = linkage_fixture()
        evidence = current["rotation_evidence"]
        current["rows"][0]["risk"][-1][1] = "block"
        current["rows"][1]["event_hold"] = "unknown"
        self.assertEqual(rotation(current, [previous])["focus"], [C])
        for flow in evidence["flows"]:
            if flow["name"] in (C, E, F):
                flow["estimated"] = True
        result = rotation(current, [previous])
        self.assertEqual(result["focus"], [])
        self.assertEqual({r["entity_id"] for r in concept(result)["observed_roles"]}, {A, B, C, D})
        for runs in ([], [previous, previous]):
            result = rotation(current, runs)
            self.assertIsNone(result["market"]["previous_sealed_return_pct"])
            self.assertIsNone(concept(result)["flow_change_cny"])

    def _switch_inputs(self):
        # Two disjoint synthetic sectors in one market. The original group
        # cools while the second moves from below to above the same benchmark.
        pair = []
        for old_group, new_group in zip(linkage_fixture(fading=True), linkage_fixture()):
            rows = old_group["rows"][:-1]
            receipts = old_group["rotation_evidence"]
            other = new_group["rotation_evidence"]
            receipts["previous_streaks"].pop(G)
            fresh = []
            for i, row in enumerate(new_group["rows"][:-1]):
                code = "SH:stock:60970" + str(i)
                fresh.append(code)
                rows.append(row | dict(entity_id=code, name="合成" + code[-6:]))
                receipts["previous_streaks"][code] = other["previous_streaks"][row["entity_id"]]
            receipts["memberships"].append(receipts["memberships"][0] | dict(name="合成新题材", members=fresh))
            receipts["flows"] = [receipts["flows"][0], other["flows"][0] | dict(
                name="合成新题材", net_cny="3000" if not pair else "-1000")]
            old_group["rows"] = rows
            old_group["context"]["sector_sizes"] = {"甲组": 12}
            up = sum(Decimal(r["price"]) > Decimal(r["prior"]) for r in rows)
            old_group["breadth"].update(universe_size=12, qualified_observed=12, qualified_up=up,
                                         qualified_down=12-up)
            pair.append(old_group)
        return pair

    def test_rotation_requires_both_sides_of_a_comparable_reversal(self):
        current, previous = map(analyzed_linkage, self._switch_inputs())
        market = rotation(current, [previous])["market"]
        self.assertEqual(market["leadership_changes"],
                         [dict(kind="concept", fading=["合成题材"], rising=["合成新题材"])])
        previous["rotation_evidence"]["flows"][1]["estimated"] = True
        self.assertEqual(rotation(current, [previous])["market"]["leadership_changes"], [])

    def test_same_close_flows_need_no_previous_net_or_formal_rotation(self):
        from datetime import timezone
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tianshu.archive import save
        from tianshu.chart_reader import read_chart

        now = datetime.now(timezone.utc)
        today, prior = self._switch_inputs()
        for item, idx in ((prior, 0), (today, 1)):
            item["rotation_evidence"]["memberships"][idx]["mainline"] = dict(state="active", basis="当日标注")
        prior["rotation_evidence"]["flows"].pop()
        current, previous = map(analyzed_linkage, (today, prior))
        db = Path(self.enterContext(TemporaryDirectory())) / "rotation.sqlite"
        save(db, previous, now)
        save(db, current, now)
        row = current["rows"][0]
        view = read_chart(db, now, True, row["signal_id"], row["snapshot_id"], sectors=True)
        self.assertEqual(view["market"]["leadership_changes"], [])
        self.assertIn("新老题材净额分流符合", " ".join(view["cohort_research"]))
        self.assertNotIn("private-", json.dumps(view))
        for change in (dict(estimated=True), dict(basis="另一个口径"), dict(net_cny="999999999999")):
            copy = deepcopy(current)
            copy["rotation_evidence"]["flows"][0].update(change)
            self.assertNotIn("净额分流", " ".join(rotation(copy, [previous])["cohort_research"]))
        current["rotation_evidence"]["flows"][0]["net_cny"] = "0"
        self.assertIn("分流未满足", " ".join(rotation(current, [previous])["cohort_research"]))
        current["rotation_evidence"]["memberships"][0]["mainline"] = dict(state="active", basis="另一主线")
        self.assertNotIn("净额分流", " ".join(rotation(current, [previous])["cohort_research"]))

    def test_bound_http_views_keep_identifiers_private(self):
        from tests import test_workbench as workbench
        c = workbench.WorkbenchTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        data, ref, permit = combined_fixture()
        bad = deepcopy(data)
        bad["market"]["rotation"]["payload"]["upstream"] = "unlicensed"
        c.ingest(bad, ref, permit, expected=1)
        c.ingest(data, ref, permit)
        with c.serve(c.db) as port:
            run, = json.loads(c.request(port))
            self.assertNotIn("rotation_evidence", run)
            row, = run["rows"]
            self.assertFalse({"book", "adjustment"} & row.keys())
            key = f"?signal={row['signal_id']}&snapshot={row['snapshot_id']}"
            facts = c.request(port, "/api/rotation" + key)
            self.assertIn("合成主题", facts)
            self.assertNotIn("unit-bars-base", facts)
            view = json.loads(facts)
            self.assertTrue(view["flows"][0]["estimated"])
            self.assertIsNone(view["etfs"][0]["net_cny"])
            query = "/api/chart" + key + "&period=day&basis="
            c.request(port, query + "unknown", expected=400)
            for basis in ("forward", "backward", "unadjusted"):
                result = c.request(port, query + basis)
                self.assertNotIn("private-", result)
                graph = json.loads(result)
                self.assertEqual(graph["basis"], basis)
                self.assertEqual(len(graph["book"]["asks"]), 5)
                self.assertEqual(graph["points"][0]["raw_close"], row["price"])
            c.request(port, "/api/rotation" + key.replace(row["snapshot_id"], "other"), expected=404)

    def test_complete_memberships_chain_volume_money_and_advancement_are_distinct(self):
        current, earlier = reviewed(), reviewed(False)
        saved = deepcopy((current, earlier))
        result = rotation(current, [current, earlier])
        self.assertEqual((current, earlier), saved)
        market = result["market"]
        self.assertEqual((market["trend_pct"], market["large_small_pp"]), ("+1.00", "+3.00"))
        self.assertEqual((market["sealed"], market["opened"], market["height"]), (1, 1, 2))
        self.assertEqual(result["series"][0]["down_limit"], 1)
        self.assertEqual(market["ladder"], [{"level": 1, "total": 2, "promoted": 1, "pct": "+50.00"}])
        self.assertEqual(market["promotion_pct"], "+50.00")
        self.assertEqual(market["volume_change_pct"], "-50.00")
        self.assertNotEqual(market["volume_change_pct"], market["amount_change_pct"])
        self.assertIn("缩量反弹", " ".join(market["facts"]))
        group = concept(result)
        self.assertEqual(group["roles"][0]["role"], "中军")
        self.assertEqual(group["diffusion_pct"], "+50.00")
        self.assertEqual(len(group["track"]), 2)
        self.assertIsNotNone(group["relative_change_pp"])
        self.assertEqual(group["volume_change_pct"], "-50.00")
        self.assertEqual(result["flows"][0]["net_cny"], "-1000")
        self.assertTrue(result["flows"][0]["estimated"])
        self.assertIsNone(result["etfs"][0]["net_cny"])
        self.assertNotIn("fixture-private", json.dumps(result, allow_nan=False))

    def test_partial_dimensions_and_one_hard_risk_never_become_zero_or_safe(self):
        run = reviewed()
        run["breadth"]["universe_size"] = 4
        run["rows"][0]["risk"] = [["市场", "block", "既有市场否决"]]
        run["rows"][1]["risk"] = []
        result = rotation(run, [reviewed(False)])
        self.assertFalse(result["market"]["complete"])
        self.assertIsNone(result["market"]["up_pct"])
        self.assertIsNone(result["market"]["sealed"])
        self.assertIsNone(result["market"]["promotion_pct"])
        self.assertIsNone(concept(result)["relative_pct"])
        self.assertEqual(result["risk"]["state"], "block")
        run["breadth"].update(qualified_observed=4, qualified_flat=1)
        result = rotation(run)
        self.assertEqual(result["market"]["up_pct"], "+50.00")
        self.assertIsNone(result["market"]["volume"])

    def test_renamed_stock_cannot_inherit_streak_or_confirm_comparable_rosters(self):
        current, previous = reviewed(), reviewed(False)
        previous["rows"][0]["name"] = "合成旧名"
        current["rotation_evidence"]["previous_streaks"].pop(A)
        result = rotation(current, [previous])
        market, group = result["market"], concept(result)
        self.assertEqual((market["sealed"], group["sealed"], len(group["track"])), (1, 1, 2))
        self.assertIn("身份延续待核", " ".join(market["facts"]))
        for field in ("height", "promotion_pct", "volume_change_pct", "amount_change_pct"):
            self.assertIsNone(market[field])
        for field in ("members_changed", "relative_change_pp", "volume_change_pct", "amount_change_pct"):
            self.assertIsNone(group[field])
        # The current dated evidence remains usable independently of the old name.
        current["rotation_evidence"]["previous_streaks"][A] = 0
        market = rotation(current, [previous])["market"]
        self.assertEqual(market["height"], 1)
        self.assertIsNone(market["promotion_pct"])

    def test_ties_missing_proof_and_composition_changes_are_not_role_or_rotation_evidence(self):
        run = reviewed()
        run["rows"][1]["amount"] = run["rows"][0]["amount"]
        self.assertIsNone(concept(rotation(run))["roles"][0]["role"])
        run["rows"][0]["bar"]["volume"] = None
        run["rows"][1]["amount"] = "8500"
        self.assertIsNone(concept(rotation(run))["roles"][0]["role"])
        prior, packet = snapshot(False)
        packet["memberships"][0]["members"] = [C, B]
        prior["rotation_evidence"] = rotation_evidence(packet, prior)
        result = rotation(reviewed(), [prior])
        self.assertIsNone(concept(result)["relative_change_pp"])
        self.assertEqual(len(concept(result)["track"]), 2)
        self.assertTrue(concept(result)["members_changed"])
        self.assertIsNone(concept(result)["volume_change_pct"])

    def test_reject_future_cross_batch_wrong_point_in_time_and_unbound_claims(self):
        run, packet = snapshot()
        scenarios = [dict(batch_id="other"), dict(previous_trade_date="2026-07-03"),
                     dict(index_roles={"large": "大盘", "small": "大盘"}),
                     dict(previous_streaks={A: True}), dict(roles=[packet["roles"][0] | {"entity_id": C}]),
                     dict(etfs=[packet["etfs"][0] | {"amount_cny": -2}]),
                     dict(flows=[packet["flows"][0] | {"estimated": "yes"}])]
        for patch in (dict(effective_at="2026-07-07T15:00:01+08:00"), dict(members=[A, A]),
                      dict(known_at="2026-07-07T15:00:01+08:00"), dict(size=1)):
            scenarios.append(dict(memberships=[packet["memberships"][0] | patch]))
        for change in scenarios:
            with self.subTest(change=change), self.assertRaises(ValueError):
                rotation_evidence(packet | change, run)

    def test_gaps_other_modes_and_ambiguous_history_do_not_extend_the_window(self):
        current, previous = reviewed(), reviewed(False)
        for history in ([], [previous | {"mode": "historical"}], [previous, previous],
                        [previous | {"as_of": "2026-07-07T15:30:00+08:00"}]):
            result = rotation(current, history)
            self.assertEqual(len(result["series"]), 1)
            self.assertIsNone(result["market"]["promotion_pct"])
            self.assertIsNone(result["market"]["amount_change_pct"])
        current["rotation_evidence"]["previous_streaks"][A] = 3
        self.assertIsNone(rotation(current, [previous])["market"]["height"])
        previous["rotation_evidence"]["previous_streaks"] = {}
        current["rotation_evidence"]["previous_streaks"][A] = 0
        self.assertIsNone(rotation(current, [previous])["market"]["promotion_pct"])
