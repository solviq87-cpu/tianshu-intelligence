"""One owner-confirmed native receipt in the scheduler, without creating a market batch."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from fractions import Fraction
import re
from urllib.parse import urlsplit

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from . import ths, ths_schedule, tickflow
from .facts import _check, _scheduled_closure, _text, _utc
from .market import _change, _percent, check_exact_amount
from .quote_rows import _STOCK, check_pricevol
from .session import market_phase, phase_end


_NAMES = {"1": "同花顺扶摇", "2": "TickFlow", "3": "通达信本机 TQ"}
_AFTER = "收盘及盘后"


def _open(at):
    phase = market_phase(at)
    local = at.astimezone(CHINA)
    _check(not _scheduled_closure(local.date()) and
           (phase in ("上午连续竞价", "下午连续竞价") or local.time() >= time(15, 30)),
           "本人确认开市后，连续竞价可核对快照，当日北京时间 15:30 起可核对不复权日 K")
    return phase


def _end(at):
    if _open(at) == _AFTER:
        return datetime.combine(at.astimezone(CHINA).date() + timedelta(days=1), time.min, CHINA)
    return phase_end(at)


@dataclass(frozen=True, slots=True)
class QuoteCheck:
    """Never serialized. The key is scoped to this call, outside the quota journal."""

    source: str
    entity: str
    at: datetime
    evidence: str = field(repr=False)
    read_secret: Callable | None = field(repr=False)
    version: str | None = None

    def credential(self):
        if self.source == "3":
            return None
        secret = self.read_secret(_NAMES[self.source] + " 专用密钥（隐藏输入，仅本次使用）　")
        _check(isinstance(secret, str) and 0 < len(secret) <= 4096 and all(32 < ord(c) < 127 for c in secret),
               "本人临时凭据格式无效")
        return secret

    def settings(self):
        daily = _open(self.at) == _AFTER
        _check(self.source in _NAMES and _STOCK.fullmatch(self.entity) and _text(self.evidence),
               "请核对沪深证券、来源及本人许可索引")
        _check(not daily or self.source in ("1", "3"), "盘后只核对已接入的不复权日 K")
        kind = "daily" if daily else "tickflow_hint" if self.source == "2" else "primary"
        if self.source == "3":
            _check(self.read_secret is None and isinstance(self.version, str)
                   and ((not daily and self.version == "TQ模块版本未回报")
                        or re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", self.version)),
                   "请按本机实际模块回报填写，不可使用客户端版本")
            route = dict(source="tdx-tq", upstream="tdx", version=self.version, url="http://127.0.0.1:17709/")
            if daily:
                route.update(format="tdx-tq-day", batch_size=1)
            else:
                route.update(format="tdx-tq-pricevol", valid_seconds=30)
        else:
            _check(self.version is None and callable(self.read_secret), "未提供本机隐藏输入")
            if self.source == "1":
                route = dict(source=ths_schedule.HOST, upstream=ths_schedule.HOST,
                             url=ths_schedule.ENDPOINTS[kind])
            else:
                route = dict(source="TickFlow", upstream="api.tickflow.org", format="tickflow-quotes",
                             url=tickflow.URL)
        route.update(daily_limit=1, min_interval_ms=6000)
        return dict(batch_id="check-quote", quote_check=self.entity, evidence_ref=self.evidence,
                    sources=sorted({route["source"], route["upstream"]}),
                    routes={kind: route},
                    valid_from=_utc(self.at), valid_until=_utc(min(_end(self.at), self.at + timedelta(minutes=2))),
                    max_bytes=1024*1024, timeout_ms=5000, retry_seconds=60)

    def guard(self, plan, kind, mode, filters, native):
        # Neither the instrument nor a URL/query can be replaced after approval.
        daily = _open(self.at) == _AFTER
        approved = dict(entity_id=[self.entity])
        if not daily or self.source == "1":
            approved["phase"] = None if daily else market_phase(self.at)
        _check(plan == self.settings() and kind in plan["routes"]
               and mode == ("daily" if daily else "intraday") and filters == approved,
               "单股核对超出本人批准范围")
        expected = None
        if self.source == "1":
            url, query = ths.request("daily" if daily else "snapshot", [self.entity],
                                     self.at.astimezone(CHINA).date().isoformat(), batch=daily)
            expected = urlsplit(url), query
        _check(native == expected, "只准访问选定的原生接口")


def approve(clock, read_secret):
    """Called only after the owner's local TTY and scheduler lock were verified."""
    start = clock()
    daily = _open(start) == _AFTER
    print("首次核对只选一路，仅一只、一次。当日同库不能改配置或改跑日常调度。已有调度或已验证的来源请退出。")
    source = input("当日不复权日 K　1 同花顺扶摇　3 通达信本机 TQ　" if daily else
                   "盘中快照　1 同花顺扶摇　2 TickFlow　3 通达信本机 TQ　").strip()
    _check(source in _NAMES and (not daily or source != "2"), "未选定本时段可用的核对来源")
    symbol = input("沪深股票代码（如 600000.SH）　").strip().upper()
    _check(re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol), "请填写带市场后缀的证券代码")
    entity = symbol[-2:] + ":stock:" + symbol[:6]
    _check(_STOCK.fullmatch(entity), "证券与市场不符")
    version = None
    if source == "3":
        version = input("日 K 需本机 tq.get_version() 实报的模块版本号　" if daily else
                        "本机 TQ 模块版本（明确未回报请输入 未回报）　").strip()
        if version == "未回报":
            version = "TQ模块版本未回报"
    evidence = input("本人留存的许可依据简称（不要填密钥）　").strip()
    _check(_text(evidence), "未登记许可依据")
    print(f"{start.astimezone(CHINA):%Y-%m-%d}  {_NAMES[source]}  {symbol}，仅在本终端显示，保留本机请求预算记录。")
    _check(input("已核实今日开市、允许自动读取和个人分析留档、剩余免费额度足够且不会扣费，输入 确认 继续　").strip()
           == "确认", "未确认权限和零费用，未发请求")
    now = clock()
    _check(start <= now < _end(start), "核对期间时钟或交易阶段已变更")
    return QuoteCheck(source, entity, now, evidence, read_secret if source != "3" else None, version)


def _snapshot(reader, entity, phase):
    packet, received, _ = ths_schedule._fetch(reader, "primary", "snapshot", [entity], phase)
    _check(len(packet["items"]) == 1, "扶摇未返回该证券")
    item, = packet["items"]
    price, prior = item["price_cny_unadjusted"], item["reference_close_cny"]
    _check(price and prior and item["volume_shares"] and item["amount_cny"]
           and all(item[key] is not None for key in ("open_cny", "high_cny", "low_cny")),
           "扶摇快照价量、日内范围或金额缺证")
    return dict(value=str(price), reference=str(prior), pct=_percent(_change(price, prior)),
                volume_shares=item["volume_shares"], amount_cny=str(item["amount_cny"]),
                vendor_time=packet["ready_time"]), received


def _day_bar(reader, scope):
    """Inspect only the licensed raw bar. No inferred prior, finality, or full-day totals."""
    entity = scope.entity
    if scope.source == "1":
        packet, received, _ = ths_schedule._fetch(reader, "daily", "daily", [entity], batch=True)
        row, = packet["items"]
        stamp = row["ready_time"]
        clock = parse_timestamp(stamp).astimezone(CHINA).time() if stamp else None
        _check(row["entity_id"] == entity and row["trade_date"] == reader.day and
               (clock in (None, time.min) or clock >= time(15, 30)) and
               row["volume_shares"] and row["amount_cny"] and
               all(row[k] is not None for k in ("open_cny", "high_cny", "low_cny", "close_cny_unadjusted")),
               "日 K 未到齐")
        check_exact_amount((row["open_cny"], row["high_cny"], row["low_cny"], row["close_cny_unadjusted"]),
                           row["volume_shares"], row["amount_cny"])
        totals = f'原报 {row["volume_shares"]} 股、{row["amount_cny"]} 元'
        timing = f'供应商报时 {clock}' if clock not in (None, time.min) else "只有日期，缺发布时刻"
    else:
        from .closing_rows import _dated_rows
        raw, received, _ = reader.request("daily", "daily", entity_id=[entity])
        row = _dated_rows(raw, "tdx-tq-day", reader.day, [entity])[entity]
        shares, wan = row["auction_shares"], row["auction_wan"]
        # Test plausibility even allowing half a displayed 0.01 万元. Do not
        # turn the rounded amount into an asserted exact CNY measurement.
        amount = Fraction(wan) * 10000
        rounding = 50 if (Fraction(wan) * 100).denominator == 1 else 0
        _check(0 < shares < 2**53 and Fraction(row["low_cny"]) * shares - rounding <= amount
               <= Fraction(row["high_cny"]) * shares + rounding, "通达信原报竞价量额超出价格范围")
        totals = f'竞价 {shares} 股、原报 {wan} 万元，不含盘后成交'
        timing = "只有日期，缺发布时刻"
    return (f'{reader.day} 不复权日 K，开 {row["open_cny"]} 高 {row["high_cny"]} 低 {row["low_cny"]} '
            f'收 {row["close_cny_unadjusted"]} 元\n{totals}，{timing}。全日口径、适用前收和独立核价待核'), received


def inspect_quote(reader, scope):
    """Return only checked scalar values. No raw body, identity text, or signal creation."""
    now = reader.checked_time()
    phase = _open(now)
    entity = scope.entity
    try:
        if phase == _AFTER:
            quote, received = _day_bar(reader, scope)
        elif scope.source == "1":
            quote, received = _snapshot(reader, entity, phase)
        elif scope.source == "2":
            # Authorization bounds keyboard time. The separate five-second
            # network budget starts only after the hidden prompt returns.
            cutoff = parse_timestamp(reader.plan["valid_until"])
            body, received, _ = reader.request("tickflow_hint", "intraday", phase=phase, entity_id=[entity],
                                              _hint_deadline=cutoff-timedelta(milliseconds=250))
            quote = tickflow.check_quote(body, received, reader.day, entity=entity)
        else:
            rows, received, _ = reader.request("primary", "intraday", phase=phase, entity_id=[entity])
            quote = check_pricevol(reader.plan["routes"]["primary"], rows, entity=entity)
    except ths.ServiceError as exc:
        raise ValueError({"denied": "扶摇拒绝授权，当日暂停", "not_ready": "扶摇尚无此证券可用回包"}
                         .get(exc.reason, "扶摇回包未通过核对")) from None
    except ConnectionRefusedError:
        raise ValueError("来源拒绝、限流或当日预算用尽，未重试") from None
    except TimeoutError:
        raise ValueError("来源超时，已计入请求预算，未重试") from None
    except (KeyError, TypeError, ArithmeticError, ValueError, RecursionError, AttributeError):
        raise ValueError("来源、证券、时点、价量或权限未通过核对，未写入行情") from None
    _check(_open(received) == phase == _open(reader.checked_time()), "实收或显示时交易阶段已变化")
    title = (f'{_NAMES[scope.source]} {entity[-6:]}.{entity[:2]} · 本次只读核对 · 本库已用 1/1 次，'
             '账户余额请核对平台\n')
    if phase == _AFTER:
        return (f'{title}{quote}，本机接收 {received.astimezone(CHINA):%Y-%m-%d %H:%M:%S.%f}。'
                '未写入业务库、未启动后台或触发信号。')
    time = quote.get("vendor_time")
    stamp = "缺报时"
    if time:
        at = parse_timestamp(time)
        _check(market_phase(at) == phase and timedelta(0) <= received-at < timedelta(seconds=60),
               "供应商报时过旧或跨交易阶段，仅核得回包，不呈现价格")
        stamp = f"供应商报时 {at.astimezone(CHINA):%Y-%m-%d %H:%M:%S.%f}"
    volume = f'{quote["volume_lots"]} 手' if "volume_lots" in quote else f'{quote["volume_shares"]} 股'
    amount = quote["amount_cny"] + " 元" if "amount_cny" in quote else "单位待核"
    return (title +
            f'原报价 {quote["value"]} 元，原报前收 {quote["reference"]} 元，涨跌 {quote["pct"]}%　'
            f'成交量 {volume}，成交额 {amount}\n{stamp}，本机接收 {received.astimezone(CHINA):%Y-%m-%d %H:%M:%S.%f}。'
            '未核实交易所源时和独立价格，未写入业务库、未启动后台或触发信号。')
