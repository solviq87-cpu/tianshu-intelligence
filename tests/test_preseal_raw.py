"""Continuous-auction snapshots, without supplied warning or seal events."""

from decimal import Decimal
from unittest import TestCase

from tests.test_momentum import at, fixture, listed
from tianshu.pools import project_pools


def snapshots():
    run, packet, histories = fixture(4)
    payload = packet["payload"]
    quotes = payload["quotes"]["items"]
    for key in ("quotes", "captured_at", "board", "max_items", "scan_seals", "sectors", "stages", "candidates"):
        del payload[key]
    scans = []
    for i, row in enumerate(run["rows"]):
        row.update(price="11" if i in (0, 3) else "10.8", amount="500000000")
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


class PresealRaw(TestCase):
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
