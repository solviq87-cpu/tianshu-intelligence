"""从工程根目录运行 python3 -B -m tests.verify_pool_entries。

仅用仓库中的合成样本。多批独立输入经本机导入、冻结、工作台回读，合计覆盖 22 池。
所有写入位于临时目录。核验期间禁止联网。--view 只在核验后使用本机合成工作台。
"""

from argparse import ArgumentParser
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import timezone
from decimal import Decimal as D, ROUND_HALF_UP
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_momentum import at, listed
from tests.test_pool_input import DAY, NOW, record
from tests.test_pool_states import KEY, combined, reserve_inputs, state_record, with_tracking
from tests.test_preseal_raw import snapshots
from tests.test_relay import prepare
from tests.test_scan_raw import sample
from tianshu.__main__ import ingest
from tianshu.archive import backup, save
from tianshu.facts import _canonical, _fingerprint, _previous
from tianshu.pipeline import analyze
from tianshu.pool_archive import public_pools
from tianshu.session_store import ingest_session
from tianshu.web import public_runs


def previous_days(count):
    days = [DAY]
    for _ in range(count):
        days.insert(0, _previous(days[0]))
    return days[:-1]


def synthetic(inputs):
    """Discard fixture scores and mock historical approvals before any write."""
    data, ref, _ = inputs
    data["mode"] = ref["source"] = "synthetic"
    ref.pop("benchmark", None)
    ref.pop("quote_origin", None)
    data["market"].pop("scores", None)
    for quote in data["observations"]:
        quote["source"] = "synthetic"
    for stock in data["evidence"]:
        stock.pop("factors", None)
    for packet in data["market"].values():
        if isinstance(packet, dict) and "mode" in packet.get("payload", {}):
            packet["payload"]["mode"] = "synthetic"
    return data, ref


def history(db, inputs):
    data, ref = synthetic(inputs)
    # Use the same archive as the CLI, including on restored copies. A
    # stateless replay would silently drop the prior five sessions' volume.
    run = analyze(data, ref, NOW, None, db=db)
    save(db, run, NOW)
    return run


def session(db, tape, permit):
    """Use the isolated demo domain for both the session and its test roster."""
    tape["mode"] = permit["mode"] = "synthetic"
    permit["sources"] = ["synthetic-bars", "synthetic-partition"]
    for packet in [permit["master"], permit["calendar"], *tape["observations"]]:
        packet["source"] = "synthetic-bars"
        for part in (packet, packet.get("payload", {})):
            if "upstream" in part:
                part["upstream"] = "synthetic-partition"
    ingest_session(db, tape, permit, NOW, demo=True)


def daily_batch(samples, market, index):
    """Construct only quotes, bars and dated facts, never fixture ranks or signal IDs."""
    day = samples[0][1][index]["trade_date"]
    inputs = record(day, next_day=DAY if day == _previous(DAY) else None)
    data, ref, _ = inputs
    data["market"]["known_at"] = ref["as_of"] = day + "T15:50:00+08:00"
    quote_template, stock_template = data["observations"].pop(), data["evidence"].pop()
    ref["closes"], ref["reference_closes"] = {}, {}
    up = down = 0
    for row, bars, features in samples:
        b = bars[index]
        if b["trade_date"] != day:
            raise ValueError("合成日线日期不齐")
        key, prior, close = row["entity_id"], D(b["prior"]), D(b["close"])
        quote, stock = deepcopy(quote_template), deepcopy(stock_template)
        quote["entity_id"] = quote["payload"]["entity_id"] = key
        quote["payload"].update(close_cny_unadjusted=close, reference_close_cny=prior)
        ref["closes"][key], ref["reference_closes"][key] = close, prior
        # Only this synthetic preseal history omits amounts. Assign one share
        # to each OHLC print and the rest to the close, never on a live path.
        volume = int(b["volume"])
        amount = (D(b["amount"]) if "amount" in b else
                  sum(D(b[k]) for k in ("open", "high", "low", "close")) + close * (volume - 4))
        stock.update(entity_id=key, name=row["name"], sector=row["sector"], is_st=row.get("is_st", False),
                     amount=amount, turnover_pct=D(b.get("turnover", 4)),
                     known_at=ref["as_of"])
        bar = stock["bar"]
        detail = bar["payload"]
        bar["entity_id"] = detail["entity_id"] = key
        detail.update(open=D(b["open"]), high=D(b["high"]), low=D(b["low"]), close=close, volume=volume,
                      float_cap_cny=features.get("float_cap_cny", detail["float_cap_cny"]),
                      upper_limit=(prior * D("1.1")).quantize(D(".01"), rounding=ROUND_HALF_UP),
                      lower_limit=(prior * D(".9")).quantize(D(".01"), rounding=ROUND_HALF_UP))
        if day == DAY and features:
            fields = ("entity_id", "upstream", "evidence_ref", "trade_date", "batch_id", "known_at")
            proof = {k: detail[k] for k in fields}
            stock["pattern_inputs"] = dict(bar, payload=dict(proof, sector=stock["sector"], values=features))
        data["observations"].append(quote)
        data["evidence"].append(stock)
        up += close > prior
        down += close < prior
    n = len(samples)
    data["market"]["breadth"]["payload"].update(universe_size=n, qualified_observed=n, qualified_up=up,
                                               qualified_down=down, qualified_flat=n-up-down)
    if day == DAY:
        for name, packet in market.items():
            packet["payload"]["batch_id"] = ref["batch_id"]
            data["market"][name] = packet
    return inputs


def prepare_history(db, samples, market):
    for i in range(len(samples[0][1]) - 1):
        history(db, daily_batch(samples, market, i))
    return daily_batch(samples, market, -1)


def frozen(db, run):
    row = run["rows"][0]
    return public_pools(db, NOW, True, row["signal_id"], row["snapshot_id"])


class PoolEntries(TestCase):
    def verify(self, db, inputs, expected, missing=()):
        """Read the actual workbench view for the batch just imported."""
        data, ref = synthetic(inputs)
        snapshot, reference = db.with_suffix(".snapshot"), db.with_suffix(".reference")
        snapshot.write_text(_canonical(data), encoding="utf-8")
        reference.write_text(_canonical(ref), encoding="utf-8")
        # Only the clock is fixed. Import, validation, SQLite and public views
        # use the same entry points as the workbench.
        with patch("tianshu.__main__.datetime") as clock, redirect_stdout(StringIO()):
            clock.now.return_value = NOW.astimezone(timezone.utc)
            ingest(db, snapshot, reference, demo=True)
        run = public_runs(db, NOW, True, focus="latest")[0]
        self.assertEqual((run["mode"], run["trade_date"], run["batch_id"]), ("synthetic", DAY, ref["batch_id"]))
        view = frozen(db, run)
        pools = {p["name"]: p for p in view["pools"]}
        self.assertEqual((len(pools), len(view["pools"])), (22, 22))
        rows = {r["entity_id"]: r for r in run["rows"]}
        self.assertEqual(set(rows), set(ref["closes"]))
        self.assertTrue(all(r["notification"] == "不发送" for r in rows.values()))
        self.assertCountEqual([(r["signal_id"], r["snapshot_id"]) for r in view["rows"]],
                              [(r["signal_id"], r["snapshot_id"]) for r in rows.values()])
        for name, pool in pools.items():
            members = pool["members"] + pool.get("inactive", [])
            self.assertEqual(len({m["entity_id"] for m in members}), len(members), name)
            for m in members:
                row = rows[m["entity_id"]]
                self.assertEqual((m["signal_id"], m["status"]), (row["signal_id"], row["status"]), name)
                self.assertIs(m["formal"], False, name)
                self.assertIsInstance(m["active"], bool, name)
                if row["status"] == "blocked":
                    self.assertIs(m["active"], False, name)
        for name, order in expected.items():
            p = pools[name]
            codes = [m["entity_id"][-6:] for m in p["members"]]
            self.assertEqual((p["state"], codes), ("ready", order.split()), name)
            if codes:
                self.covered.add(name)
        for name in missing:
            self.assertEqual((pools[name]["state"], pools[name]["members"]), ("missing", []), name)
        return view, pools

    def scan(self):
        db = self.root / "scan.db"
        run, market, histories = sample()
        packet = market["system_picks"]
        raw = packet["payload"]["raw_scan"]
        raw["flow_gate"] = dict(threshold_pct=6, known_at=at("15:10:00"), evidence_ref="synthetic-gate",
                                sectors=listed([dict(name="合成", main_inflow_cny=123)]))
        catchup = market["catchup"] = deepcopy(packet)
        del catchup["payload"]["raw_scan"]
        catchup["payload"]["sectors"] = listed([])
        samples = []
        for row, item in zip(run["rows"], raw["universe"]["items"]):
            price = D(row["prior"])
            features = dict(float_cap_cny=item["float_cap_cny"], main_inflow_cny=item["main_inflow_cny"],
                            main_inflow_3d_cny=sum(f["main_net_cny"] for f in item["funds"]),
                            streak=0, sector_limit_count=0, sector_pct=2, auction_price=price,
                            auction_minutes=[dict(time=t, price=price, volume=v)
                                             for t, v in (("09:19", 100), ("09:23", 110), ("09:25", 200))],
                            auction_amount_cny=500_000, breaks=0, seal_amount_cny=0,
                            whale=True, whale_net_cny=200_000_000)
            samples.append((row, histories[row["entity_id"]], features))
        inputs = prepare_history(db, samples, market)
        for case in ("gate", "roster", "risk"):
            branch = self.root / f"{case}.db"
            backup(db, branch)
            variant = deepcopy(inputs)
            source = variant[0]["market"]
            scan = source["system_picks"]["payload"]["raw_scan"]
            if case == "gate":
                del scan["flow_gate"]
                self.verify(branch, variant, {}, missing=["十四条件"])
            elif case == "roster":
                scan["universe"]["count"] += 1
                self.verify(branch, variant, {}, missing=["系统精选", "短线信号", "重点跟踪", "十四条件", "趋势轨道", "小阳线"])
            else:
                source["risk"].update(blocked=True, reason="合成硬风险")
                _, pools = self.verify(branch, variant, {"系统精选": "", "短线信号": "", "重点跟踪": ""})
                self.assertEqual(len(pools["短线信号"]["inactive"]), 3)
        _, pools = self.verify(db, inputs, {
            "系统精选": "990000 990001 990002", "短线信号": "990000 990002 990001", "重点跟踪": "990000 990002 990001",
            "十四条件": "990000 990001 990003", "量化发现": "990003", "全部命中": "990003", "趋势轨道": "990001",
            "稳态上行": "990000 990002 990003 990001", "小阳线": "990000 990002", "补涨链": "",
        })
        self.assertEqual(pools["量化发现"]["members"], pools["全部命中"]["members"])

    def preseal(self):
        db = self.root / "preseal.db"
        run, packet, histories = snapshots()
        samples = []
        quotes = packet["payload"]["snapshots"]["scans"]["items"][-1]["quotes"]["items"]
        for row, quote in zip(run["rows"], quotes):
            self.assertEqual(row["entity_id"], quote["entity_id"])
            bars = histories[row["entity_id"]]
            bars[-1].update(row["bar"], prior=row["prior"], close=row["price"], amount=row["amount"], turnover=6)
            samples.append((row | {"is_st": quote["is_st"]}, bars, {}))
        inputs = prepare_history(db, samples, {"preseal": packet})
        _, pools = self.verify(db, inputs, {"封板前哨": "600000 600001"})
        p = pools["封板前哨"]
        self.assertEqual([event["kind"] for event in p["triggers"]], ["seal", "surge", "rush"])
        self.assertEqual(p["risk_veto"], ["SH:stock:600002"])

    def tracking(self):
        db = self.root / "tracking.db"
        for i, day in enumerate(previous_days(59)[:-1]):
            inputs = state_record(day)
            data, ref, _ = inputs
            prior, price = (D("9.9"), 10) if i % 2 else (10, D("9.9"))
            data["observations"][0]["payload"].update(close_cny_unadjusted=price, reference_close_cny=prior)
            ref["closes"][KEY], ref["reference_closes"][KEY] = price, prior
            data["evidence"][0]["bar"]["payload"].update(close=price, upper_limit=prior*D("1.1"),
                                                        lower_limit=prior*D(".9"), high=D("10.8"))
            data["market"]["breadth"]["payload"].update(qualified_flat=0, qualified_up=i%2, qualified_down=1-i%2)
            history(db, inputs)
        previous = frozen(db, history(db, with_tracking(_previous(DAY))))
        inputs = with_tracking(DAY, previous["wash_digest"])
        tape, permit = combined(inputs)
        session(db, tape, permit)
        market = inputs[0]["market"]
        auction = market["auction"]["payload"]
        auction["opening"]["items"][0]["observation_id"] = _fingerprint(tape["observations"][0])
        auction["source_order"]["items"][0]["prior"].update(origin="initial", ema=None)
        market["momentum"]["payload"].update(stages=None, candidates=None)
        corrupt = deepcopy(inputs)
        corrupt[0]["market"]["wash_pool"]["payload"]["continuity"]["previous_digest"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "洗盘跟踪前档"):
            history(db, corrupt)
        restored = self.root / "restored.db"
        backup(db, restored)
        view, _ = self.verify(db, inputs, {"竞价共振": "009999", "盘中动量": "009999", "洗盘观察": "009999"})
        self.assertNotEqual(view["wash_digest"], previous["wash_digest"])
        recovered = history(restored, inputs)
        self.assertIn("volume_ratio", recovered["rows"][0]["derived"])
        self.assertEqual(view, frozen(restored, recovered))

    def relay(self, level):
        db = self.root / f"relay{level}.db"
        for day in previous_days(24):
            inputs = state_record(day)
            if level == 2:
                data, ref, _ = inputs
                prior = D("9.09")
                close = 10 if day == _previous(DAY) else prior
                data["observations"][0]["payload"].update(close_cny_unadjusted=close, reference_close_cny=prior)
                ref["closes"][KEY], ref["reference_closes"][KEY] = close, prior
                data["evidence"][0]["bar"]["payload"].update(open=prior, close=close, high=close, low=prior,
                                                            upper_limit=10, lower_limit=D("8.18"))
                data["evidence"][0]["amount"] = int(15_000_000 * (prior + close))
                data["market"]["breadth"]["payload"].update(qualified_flat=int(close == prior),
                                                            qualified_up=int(close > prior))
            history(db, inputs)
        inputs, source = prepare(db, automatic=True, history=0)
        data, ref, grant = inputs
        receipt = source["observations"][0]
        receipt["received_time"] = at("15:00:01")
        receipt["payload"]["board"].update(previous_streak=level-1, sector_streak=level)
        data["market"]["relay"]["payload"]["boards"]["items"][0]["streak"] = level
        tape = dict(trade_date=DAY, batch_id=ref["batch_id"], as_of=at("15:02:00"), observations=[receipt])
        permit = dict(grant, master=source["master"], calendar=dict(source["calendar"], known_at=at("09:00:00")))
        session(db, tape, permit)
        if level == 1:
            self.verify(db, inputs, {"涨停图谱": "009999", "一进二": "009999", "二进三": "", "连板接力": "", "异动轨迹": ""})
        else:
            _, pools = self.verify(db, inputs, {"涨停图谱": "009999", "一进二": "", "二进三": "009999",
                                                 "连板接力": "009999", "异动轨迹": "009999"})
            self.assertEqual(pools["二进三"]["members"], pools["连板接力"]["members"])

    def models(self):
        db = self.root / "model.db"
        for day in previous_days(59):
            history(db, record(day))
        branch = self.root / "fund.db"
        backup(db, branch)
        self.verify(db, record(models=True), {"全市场扫描": "990099", "形态前沿": "990099"})
        inputs = reserve_inputs()
        # The source fixture also contains published lists and events. None
        # are used to derive the pool results in this verification.
        for field in ("system_picks", "shortline", "preseal"):
            del inputs[0]["market"][field]
        self.verify(branch, inputs, {"蓄势池": "990099", "补涨链": "990099"}, missing=["全市场扫描"])

    def test_pool_entries(self):
        with TemporaryDirectory() as folder, patch("socket.socket", side_effect=AssertionError("禁止联网")):
            self.root = Path(folder)
            self.covered = set()
            self.scan()
            self.preseal()
            self.tracking()
            self.relay(1)
            self.relay(2)
            self.models()
            self.assertEqual(len(self.covered), 22)
        print("合成样本 22 池均有独立核对的正例，已验证零命中、缺证、风险否决及备份回读。")
        print("日线和资金按原始字段复算，盘中使用合成撮合和快照，洗盘观察核对跨日前档。")
        print("全市场扫描、形态前沿、蓄势池使用冻结模型统计。未验证真实行情，未发送通知。")


def trial():
    cases = {"扫描": ("scan", "scan"), "风险": ("scan", "risk"), "缺证": ("scan", "gate"),
             "前哨": ("preseal", "preseal"), "盘中": ("tracking", "tracking"),
             "首板": ("relay", "relay1"), "接力": ("relay", "relay2"),
             "模型": ("models", "model"), "蓄势": ("models", "fund")}
    parser = ArgumentParser(description="隔离核验原有 22 池。可选择一组已核合成样本在本机查看。")
    parser.add_argument("--view", choices=cases)
    parser.add_argument("--port", type=int, default=3000)
    args = parser.parse_args()
    check = PoolEntries()
    if not args.view:
        check.test_pool_entries()
        return
    from tianshu.web import serve
    method, batch = cases[args.view]
    with TemporaryDirectory() as folder:
        check.root = Path(folder)
        check.covered = set()
        print("正在用合成样本复算。临时数据关闭后清除，不发送通知。", flush=True)
        with patch("socket.socket", side_effect=AssertionError("禁止联网")):
            if method == "relay":
                check.relay(int(batch[-1]))
            else:
                getattr(check, method)()
        print("已核对合成样本。在「选股」中打开「选股池」。按 Ctrl+C 退出。", flush=True)
        try:
            serve(check.root / (batch + ".db"), "127.0.0.1", args.port, demo=True)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    trial()
