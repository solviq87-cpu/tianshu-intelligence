"""Continuous-auction snapshots, without supplied warning or seal events."""

from copy import deepcopy
from decimal import Decimal
import json
from unittest import TestCase
from unittest.mock import patch

from tests.test_momentum import at, fixture, listed
from tianshu.auction import _Missing
from tianshu.facts import _canonical
from tianshu import preseal
from tianshu.pools import project_pools


def snapshots():
    run, packet, histories = fixture(4)
    payload = packet["payload"]
    quotes = payload["quotes"]["items"]
    for key in ("quotes", "captured_at", "board", "max_items", "scan_seals", "sectors", "stages", "candidates"):
        del payload[key]
    scans = []
    for i, row in enumerate(run["rows"]):
        row.update(price="11" if i in (0, 3) else "10.8", amount="525000000")
        row["bar"].update(open="10", high="11", low="10", volume="50000000", limit_pct=10)
        if i == 1:
            history = histories[row["entity_id"]]
            # Last 25 completed sessions: a pullback from 12.5 then two rising closes.
            prices = ["10"]*4 + ["10.8", "11.6", "12.4", "11.6", "10.8", "10"] + ["9.8"]*13 + ["9.9", "10"]
            for j, bar in enumerate(history[-26:-1]):
                prior = prices[j-1] if j else history[-27]["close"]
                bar.update(close=prices[j], prior=prior, open=prior, low=str(min(map(Decimal, [prior, prices[j]]))),
                           high="12.5" if j == 6 else str(max(map(Decimal, [prior, prices[j]]))))
    payload["current_seals"] = listed([run["rows"][i]["entity_id"] for i in (0, 3)])
    for n, time in enumerate(("10:00:00", "10:01:00", "10:32:00")):
        items = []
        for i, template in enumerate(quotes):
            q = {k: v for k, v in template.items() if k != "prior"}
            sealed = i == 3 or i == 0 and n == 2
            gain = 10 if sealed else (8 if i == 1 else 4)
            q.update(source_time=at(time), received_time=at(time), is_st=i == 2, tradable=True,
                     big_net_cny=2000000, super_net_cny=0, main_net_cny=2000000, main_pct=1,
                     float_cap_cny=5000000000, speed_pct=1, high_cny=10+Decimal(gain)/10,
                     pct=gain, price_cny=10+Decimal(gain)/10, seal_shares=5000000 if sealed else 0)
            items.append(q)
        scans.append(dict(captured_at=at(time), quotes=listed(items)))
    payload["snapshots"] = dict(start="cold-continuous", scans=listed(scans))
    return run, packet, histories


def project(run, packet, histories):
    pools = project_pools(run, market=dict(preseal=packet), histories=histories)
    return next(p for p in pools if p["name"] == "封板前哨")


def continuation():
    run, packet, histories = snapshots()
    raw = packet["payload"]["snapshots"]
    shots = raw["scans"]["items"]
    prior = {k: run[k] for k in ("mode", "trade_date", "batch_id")}
    prior.update(start=raw["start"], scans=listed(shots[:1]), known_at=at("10:00:01"),
                 evidence_ref="synthetic-earlier-shots")
    raw.update(start="continue", prior=prior, scans=listed(shots[1:]))
    return run, packet, histories


def live_rows(shot):
    return {q["entity_id"]: dict(entity_id=q["entity_id"], name=q["name"], sector=q["sector"],
                                 prior=str(q["reference_close_cny"]), price=str(q["price_cny"]),
                                 kind="trade", source_time=q["source_time"], received_time=q["received_time"],
                                 status="观察") for q in shot["quotes"]["items"]}


class PresealRaw(TestCase):
    def test_live_cold_start_and_restart_advance_one_frame_without_closing_inputs(self):
        run, packet, histories = snapshots()
        day = run["trade_date"]
        shots = packet["payload"]["snapshots"]["scans"]["items"]
        prior = {k: v[:-1] for k, v in histories.items()}
        # A surge at 10:00 must prevent a rush at 10:01, including after a restart.
        shots[0]["quotes"]["items"][1].update(pct=4, price_cny=Decimal("10.4"), high_cny=Decimal("10.4"))
        for shot in shots[1:]:
            shot["quotes"]["items"][0]["tradable"] = False
        events, state = [], None
        with patch.object(preseal, "_check_scan", wraps=preseal._check_scan) as check:
            for i, shot in enumerate(shots):
                rows = live_rows(shot)
                before = deepcopy((shot, rows, prior, state))
                fired, vetoed, new = preseal.live_preseal(day, shot, rows, prior, state)
                self.assertEqual(check.call_count, i + 1)
                self.assertEqual((shot, rows, prior, state), before)
                self.assertEqual([e["kind"] for e in fired], [["surge", "surge"], [], ["seal", "rush"]][i])
                if i:
                    self.assertEqual(vetoed["SH:stock:600000"], (at("10:01:00"), "不可交易"))
                state = json.loads(_canonical(new), parse_float=Decimal)
                self.assertEqual(new, state)
                events.extend(fired)
        closed = project(run, packet, histories)
        self.assertEqual(closed["triggers"], events[::-1])
        self.assertEqual(closed["risk_veto"], sorted(vetoed))

    def test_live_rejects_unbound_quote_cross_day_replay_and_unverified_state(self):
        run, packet, histories = snapshots()
        day = run["trade_date"]
        first, second, _ = packet["payload"]["snapshots"]["scans"]["items"]
        _, _, state = preseal.live_preseal(day, first, live_rows(first), histories, None)
        saved = _canonical(state)
        for stamp, shot, rows, previous in (
                (day, first, live_rows(first), state),
                ("2026-12-30", second, live_rows(second), state),
                (day, second, live_rows(first), state),
                (day, second, live_rows(second), dict(state, score=99)),
                (day, second, live_rows(second), dict(state, trade_date="2026-12-28")),
                (day, dict(second, events=[]), live_rows(second), state)):
            with self.assertRaises((ValueError, _Missing)):
                preseal.live_preseal(stamp, shot, rows, histories, previous)
        with self.assertRaises(_Missing):
            preseal.live_preseal(day, first, live_rows(first), {}, None)
        self.assertEqual(_canonical(state), saved)

    def test_live_no_board_still_vetoes_and_first_board_requires_verified_history(self):
        run, packet, histories = snapshots()
        first, second, third = packet["payload"]["snapshots"]["scans"]["items"]
        day, key = run["trade_date"], "SH:stock:600000"
        first["quotes"]["items"][3]["seal_shares"] = 0
        events, vetoed, state = preseal.live_preseal(day, first, live_rows(first), {}, None)
        self.assertEqual(events, [])
        self.assertEqual(vetoed["SH:stock:600002"], (at("10:00:00"), "风险警示或退市"))
        with self.assertRaises(_Missing):
            preseal.live_preseal(day, second, live_rows(second), {}, state)
        histories[key] = histories[key][-5:-1]
        prices = ["6.83", "7.51", "8.26", "9.09", "10"]
        for b, old, new in zip(histories[key], prices, prices[1:]):
            b.update(prior=old, open=old, low=old, close=new, high=new)
        fired, vetoed, state = preseal.live_preseal(day, second, live_rows(second), histories, state)
        self.assertEqual([(e["kind"], e["entity_id"]) for e in fired], [("rush", "SH:stock:600001")])
        self.assertEqual(vetoed[key], (at("10:01:00"), "此前连续四日涨停"))
        new, vetoed, _ = preseal.live_preseal(day, third, live_rows(third), histories,
                                              json.loads(_canonical(state), parse_float=Decimal))
        self.assertEqual(vetoed[key], (at("10:01:00"), "此前连续四日涨停"))
        self.assertEqual(project(run, packet, histories)["triggers"], (fired + new)[::-1])

    def test_earlier_receipts_carry_original_detection_and_cooldown(self):
        full = project(*snapshots())
        run, packet, histories = continuation()
        before = deepcopy((run, packet, histories))
        resumed = project(run, packet, histories)
        self.assertEqual((run, packet, histories), before)
        for key in ("members", "risk_veto", "lifecycle", "warned_count", "triggers"):
            self.assertEqual(resumed[key], full[key])
        self.assertEqual(resumed["lifecycle"][0], dict(
            entity_id="SH:stock:600001", signal_id="sig1", first_at=at("10:00:00"), first_kind="rush",
            first_source_time=at("10:00:00"), first_price="10.8",
            first_seal_at=None, revoked_at=None, reason=None))
        self.assertEqual(resumed["lifecycle"][1]["first_seal_at"], at("10:32:00"))
        raw = packet["payload"]["snapshots"]
        for change in (dict(mode="daily"), dict(batch_id="another"), dict(trade_date="2026-12-28"),
                       dict(known_at=at("10:01:00")), dict(known_at=at("09:59:59")),
                       dict(evidence_ref=""), dict(cooldown={}), dict(start="cold-open", scores=[99])):
            altered = deepcopy(packet)
            altered["payload"]["snapshots"]["prior"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                project(run, altered, histories)
        raw["prior"]["scans"]["count"] += 1
        self.assertEqual(project(run, packet, histories)["state"], "missing")
        del raw["prior"]
        self.assertEqual(project(run, packet, histories)["state"], "missing")

    def test_risk_revokes_prior_trigger_even_when_no_stock_is_currently_sealed(self):
        for change in (dict(is_st=True), dict(tradable=False)):
            run, packet, histories = continuation()
            shots = packet["payload"]["snapshots"]["scans"]["items"]
            quotes = shots[0]["quotes"]["items"]
            quotes[3]["seal_shares"] = 0
            quotes[0].update(change)
            pool = project(run, packet, histories)
            self.assertEqual([r["signal_id"] for r in pool["members"]], ["sig1"])
            row, = pool["inactive"]
            self.assertEqual((row["signal_id"], row["active"], row["status"]), ("sig0", False, "blocked"))
            self.assertIn("前哨已失效", "".join(row["reasons"]))
            record = next(v for v in pool["lifecycle"] if v["signal_id"] == "sig0")
            self.assertEqual((record["first_at"], record["revoked_at"], record["first_seal_at"]),
                             (at("10:00:00"), at("10:01:00"), at("10:32:00")))
            self.assertEqual(run["rows"][0]["status"], "observe")

    def test_same_instant_cannot_hide_mutation_or_retime_a_receipt(self):
        run, packet, history = snapshots()
        group = packet["payload"]["snapshots"]["scans"]
        original = group["items"][-1]
        duplicate = deepcopy(original)
        group["items"].append(duplicate)
        group["count"] += 1
        original["quotes"]["items"][0]["source_time"] = "2026-12-29T02:32:00Z"
        duplicate["captured_at"] = at("10:32:01")
        self.assertEqual(project(run, packet, history)["state"], "ready")
        for change in (dict(speed_pct=5), dict(received_time=at("10:32:01")), dict(is_st=True)):
            altered = deepcopy(packet)
            altered["payload"]["snapshots"]["scans"]["items"][-1]["quotes"]["items"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                project(run, altered, history)

    def test_reseal_does_not_turn_a_late_warning_into_an_early_one(self):
        run, packet, history = snapshots()
        shots = packet["payload"]["snapshots"]["scans"]["items"]
        shots[0]["quotes"]["items"][0].update(price_cny=11, high_cny=11, pct=10, seal_shares=5000000)
        shots[1]["quotes"]["items"][0]["high_cny"] = 11
        pool = project(run, packet, history)
        row = next(v for v in pool["lifecycle"] if v["signal_id"] == "sig0")
        self.assertEqual((row["first_seal_at"], row["first_at"]), (at("10:00:00"), at("10:01:00")))
        self.assertEqual(pool["warned_count"], 0)
        self.assertIn("首次实报封板 " + at("10:00:00"), pool["members"][0]["reasons"])

    def test_closing_risk_revokes_at_review_without_replacing_the_first_quote(self):
        run, packet, history = snapshots()
        run["rows"][0].update(status="blocked", reasons=["公告硬风险"])
        first = packet["payload"]["snapshots"]["scans"]["items"][0]["quotes"]["items"][0]
        first["source_time"] = at("09:59:54")
        pool = project(run, packet, history)
        row = next(v for v in pool["lifecycle"] if v["signal_id"] == "sig0")
        self.assertEqual((row["first_source_time"], row["first_at"], row["first_price"], row["revoked_at"]),
                         (at("09:59:54"), at("10:00:00"), "10.4", run["as_of"]))
        self.assertIn("公告硬风险", pool["inactive"][0]["reasons"])
        packet.update(quality="missing", source_time=None, payload=None)
        self.assertEqual(project(run, packet, history)["state"], "missing")

    def test_distance_to_high_uses_current_price_only_after_cooldown(self):
        run, packet, history = continuation()
        history["SH:stock:600001"][-19]["high"] = "13.2"
        shots = packet["payload"]["snapshots"]["scans"]["items"]
        for shot in shots:
            shot["quotes"]["items"][1].update(pct=9, price_cny=Decimal("10.9"), high_cny=Decimal("10.9"))
        pool = project(run, packet, history)
        (rush,) = [e for e in pool["triggers"] if e["kind"] == "rush"]
        self.assertEqual(rush["at"], at("10:01:00"))
        # The same security first triggers surge. Its next otherwise valid rush
        # is disabled during the original 30-minute cooldown, across the split.
        first = packet["payload"]["snapshots"]["prior"]["scans"]["items"][0]["quotes"]["items"][1]
        first.update(pct=4, price_cny=Decimal("10.4"), high_cny=Decimal("10.4"))
        resumed = project(run, packet, history)
        (rush,) = [e for e in resumed["triggers"] if e["kind"] == "rush"]
        self.assertEqual(rush["at"], at("10:32:00"))

    def test_surge_rush_seal_risk_cooldown_and_unsealed(self):
        args = snapshots()
        pool = project(*args)
        self.assertEqual([r["signal_id"] for r in pool["members"]], ["sig0", "sig1"])
        self.assertEqual((pool["warned_count"], pool["sealed_count"]), (1, 2))
        self.assertEqual([e["kind"] for e in pool["triggers"]], ["seal", "surge", "rush"])
        self.assertEqual(pool["risk_veto"], ["SH:stock:600002"])
        self.assertTrue(all(not r["formal"] for r in pool["members"]))
        # Loss of the board before close removes the hit, never the fired warning.
        args[0]["rows"][0]["price"] = "10.9"
        args[1]["payload"]["current_seals"] = listed(["SH:stock:600003"])
        changed = project(*args)
        self.assertEqual(changed["warned_count"], 0)
        self.assertEqual(changed["triggers"], pool["triggers"])

    def test_stale_quote_missing_history_and_cross_day_fail_closed(self):
        run, packet, history = snapshots()
        scans = packet["payload"]["snapshots"]["scans"]["items"]
        self.assertEqual(project(run, packet, {})["state"], "missing")
        q = scans[0]["quotes"]["items"][0]
        q["source_time"] = at("09:59:44")
        self.assertEqual(project(run, packet, history)["state"], "missing")
        q["source_time"] = at("10:00:00")
        scans[-1]["captured_at"] = "2026-12-30T10:32:00+08:00"
        with self.assertRaises(ValueError):
            project(run, packet, history)
