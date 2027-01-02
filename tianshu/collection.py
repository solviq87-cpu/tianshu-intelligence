"""One private, opt-in JSON reader. No discovery, redirects or ambient credentials."""
from contextlib import suppress
from datetime import timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from itertools import combinations
from posixpath import normpath
import re
import socket
from threading import Event, Thread, Timer
from time import monotonic
from urllib.parse import urlsplit, urlencode
from urllib.request import getproxies_environment, proxy_bypass_environment

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, OBSERVATION_ONLY_FEEDS, _source_id, feed_host
from .facts import _canonical, _check, _fingerprint, _simulated_source, _text, _utc
from .collection_state import (BASIC, HINTS, HINT_TIMEOUT_SECONDS, HINT_DIRECT_MAX_SECONDS, TQ_MORE,
                               RequestPending, TQMethodUnavailable, _replace, decode, private_read, runtime)


_TQ_URL = "http://127.0.0.1:17709/"
_SPOT = {"eastmoney-clist": "eastmoney", "tencent-quote": "tencent", "sina-quote": "sina", **BASIC}
_DAY = {"tdx-tq-day": "tdx", "akshare-day-em": "eastmoney"}
_TQ = {"tdx-tq-pricevol", "tdx-tq-day", "tdx-tq-more"}
_CLOSE = {"sse-close": "sse", "szse-close": "szse", "baostock-day": "baostock", **_DAY}
_RAW = {"tencent-quote": "text/plain", "sina-quote": "text/plain", "baostock-day": "text/csv",
        "eastmoney-clist": "application/json", "akshare-day-em": "application/json", "tdx-tq-day": "application/json",
        "tdx-tq-more": "application/json"}


def _endpoint(route, sources):
    fields = {"url", "source", "upstream", "daily_limit", "min_interval_ms"}
    hint = route.get("format") in HINTS.values()
    if hint:
        fields.add("format")
    elif "format" in route:
        wire = route["format"]
        expected = "tdx" if wire == "tdx-tq-more" else (_SPOT | _CLOSE).get(wire)
        _check(expected and _source_id(route["upstream"]) == expected
               and feed_host(route["source"]) in (None, expected), "原始格式与获准来源或上游不符")
        if wire in _DAY or wire in BASIC or wire == "tdx-tq-more":
            from .quote_rows import tq_unreported
            fields.add("version")
            version = route.get("version")
            _check(tq_unreported(route) or isinstance(version, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", version),
                   "须登记实际软件版本，仅通达信本机基础价量可显式标记 TQ模块版本未回报")
        if wire in _TQ:
            _check(route["url"] == _TQ_URL, "通达信仅接受本人已核准的本机客户端地址")
        if wire == "tdx-tq-more":
            fields.add("fields")
            names = route.get("fields")
            _check(isinstance(names, list) and names and all(isinstance(k, str) and k in TQ_MORE for k in names)
                   and len(set(names)) == len(names), "须逐项核准通达信收盘补充字段")
        if wire in _SPOT:
            fields.update({"format", "valid_seconds"})
            _check(type(route["valid_seconds"]) is int and 0 < route["valid_seconds"] <= 86400,
                   "盘中原件须有获准有效期")
        else:
            fields.update({"format", "batch_size"})
            _check(type(route["batch_size"]) is int and route["batch_size"] > 0
                   and (wire == "baostock-day" or wire in _DAY or wire in _TQ or route["source"] == expected.upper())
                   and (wire not in _TQ or route["batch_size"] <= 100),
                   "收盘原件来源或请求批量不符")
    _check(route.keys() == fields
           and type(route["daily_limit"]) is int and route["daily_limit"] > 0
           and type(route["min_interval_ms"]) is int and route["min_interval_ms"] >= 0
           and {route["source"], route["upstream"]} <= sources, "采集源或请求预算未获核准")
    url = route["url"]
    _check(isinstance(url, str) and url.isascii() and url.isprintable()
           and not any(c in url for c in " ?#@\\%"), "来源地址不得包含凭据或参数")
    target = urlsplit(url)
    _check(target.hostname and (target.scheme == "https" or
           target.scheme == "http" and target.hostname == "127.0.0.1" and target.port)
           and target.port != 0 and target.path.startswith("/") and not target.path.startswith("//"),
           "仅允许明确的 HTTPS 来源或指定端口的本机回环服务")
    declared = feed_host(route["source"])
    _check(not declared or declared == _source_id(route["upstream"]), "已识别的来源与申报上游不符")
    provider = feed_host(target.hostname)
    _check(not provider or provider == _source_id(route["upstream"]),
           "已识别的直连提供方与申报上游不符")
    upstream = _source_id(route["upstream"])
    if route.get("format") == "tickflow-quotes":
        from .tickflow import URL
        _check(url == URL and declared == upstream == "tickflow"
               and route["daily_limit"] <= 2400 and route["min_interval_ms"] >= 6000,
               "TickFlow 仅接受获准的官方免费报价接口及原上游预算")
    elif hint:
        # Same private permission as other routes; only the documented free
        # endpoints or an explicitly configured local replay are allowed.
        path = "/v1/" + route["format"].split("-")[1]
        direct = url == "https://api.ashareapi.com" + path
        replay = target.scheme == "http" and target.port != 17709 and target.path == path
        _check((direct or replay) and declared == upstream == "ashareapi"
               and route["daily_limit"] <= 66 and route["min_interval_ms"] >= 31000,
               "低频观察仅接受官方免费 HTTPS 或本机核验，同源每日最多 66 次、每次至多 30 条、间隔至少 31 秒")
    else:
        _check(not OBSERVATION_ONLY_FEEDS & {upstream, _source_id(route["source"])},
               "未核实源时和上游的来源仅可进入隔离观察")
    return target


def validate(plan):
    flags = {"automated_collection", "local_analysis_and_archive", "no_added_cost"}
    keys = flags | {"evidence_ref", "batch_id", "valid_from", "valid_until", "sources",
                    "timeout_ms", "max_bytes", "routes", "daily_at", "retry_seconds"}
    if "observation_only" in plan:
        keys.remove("daily_at")
        keys.add("observation_only")
    elif "daily" not in plan["routes"] and "intraday" in plan:
        keys.remove("daily_at")
    if "closing_at" in plan:
        _check("daily" in plan["routes"], "收盘封板须有日线来源及单独许可")
        keys.add("closing_at")
    _check(plan.keys() - {"intraday", "study", "events", "financial_api", "tickflow_api"} == keys and all(plan[k] is True for k in flags)
           and _text(plan["evidence_ref"]) and _text(plan["batch_id"])
           and all(type(plan[k]) is int and 0 < plan[k] < 2**31
                   for k in ("timeout_ms", "max_bytes", "retry_seconds"))
           and parse_timestamp(plan["valid_from"]) < parse_timestamp(plan["valid_until"]),
           "须核对自动采集、本地分析留档、零费用许可、完整预算和时段")
    sources = plan["sources"]
    _check(isinstance(sources, list) and sources and all(_text(s) and not _simulated_source(s)
           for s in sources) and len(set(sources)) == len(sources), "许可缺少明确的实际来源及上游")
    routes = plan["routes"]
    if "observation_only" in plan:
        news = "events" in plan
        allowed_keys = keys | ({"financial_api", "events"} if news else set())
        _check(plan.keys() == allowed_keys and plan["observation_only"] is True
               and routes.keys() == ({"primary", "breadth_hint", "daily"} if news else {"primary", "breadth_hint"})
               and routes["primary"]["format"] == "tdx-tq-pricevol"
               and routes["primary"]["daily_limit"] <= 1000
               and routes["primary"]["min_interval_ms"] >= 15000
               and routes["breadth_hint"]["format"] == HINTS["breadth_hint"]
               and routes["breadth_hint"]["url"] == "https://api.ashareapi.com/v1/changedist"
               and 1000 <= plan["timeout_ms"] <= 5000, "仅限本机基础价量与低频分布隔离观察")
        for route in routes.values():
            _endpoint(route, set(sources))
        if news:
            from .market_news import validate_observation
            validate_observation(plan)
        return
    required = {"context"}
    if "daily_at" in keys:
        required.update({"daily", "reference"})
    optional = {"daily_fallback", "reference_fallback"} if "daily" in required else set()
    for name, route in routes.items():
        if name in HINTS:
            _check("intraday" in plan and route.get("format") == HINTS[name], "低频观察须核对接口与原件类型")
            optional.add(name)
            continue
        if "format" in route:
            wire = route["format"]
            _check(wire not in HINTS.values(), "低频观察不得进入主备、校时或独立核价")
            if wire == "tdx-tq-more":
                _check(name == "tq_more", "通达信扩展字段不能充当日线、盘中或独立核价")
            elif wire in _SPOT:
                _check(name == "primary" or name == "fallback" and wire not in BASIC,
                       "基础观察只能作主路，独立补采须有逐股时刻")
            elif name in ("daily", "daily_fallback"):
                required.add("daily_inputs")
            else:
                _check(wire in ("sse-close", "szse-close") and name in ("reference", "reference_fallback"),
                       "核价须有同股源端时刻")
    _check(("tickflow_api" in plan) == ("tickflow_hint" in routes), "TickFlow 路由与本人许可须同时配置")
    if "tickflow_api" in plan:
        from .tickflow import validate_settings
        validate_settings(plan)
    if "financial_api" in plan:
        from .ths_schedule import validate_routes
        if validate_routes(plan):
            required.add("daily_inputs")
    if "tq_more" in routes:
        more = routes["tq_more"]
        _check("daily_inputs" in required and more.get("format") == "tdx-tq-more"
               and all(r.get("version") in (more.get("version"), "TQ模块版本未回报") for r in routes.values()
                       if r.get("format") in _TQ),
               "通达信扩展字段须绑定同版本本机接口及收盘补充依据")
        optional.add("tq_more")
    if "events" in plan:
        from .auto_events import validate_settings as check_subscription
        check_subscription(plan)
        required.add("events")
    if "study" in plan:
        _check("daily" in required, "自动学习日报需要已核准的收盘批次")
        required.add("study")
    if "intraday" in plan:
        from .auto_session import validate_settings
        required.add("primary")
        optional.update({"moves", "fallback"})
        validate_settings(plan)
    _check(required <= routes.keys() <= required | optional, "采集能力与核准来源不符")
    budgets = {}
    for route in routes.values():
        _endpoint(route, set(sources))
        upstream = _source_id(route["upstream"])
        key = (route["daily_limit"], route["min_interval_ms"])
        _check(budgets.setdefault(upstream, key) == key, "同上游请求额度须统一")
    legs = ("daily", "reference", "daily_fallback", "reference_fallback")
    for left, right in combinations((routes[k] for k in legs if k in routes), 2):
        _independent(left, right)
    if "tq_more" in routes:
        for leg in ("reference", "reference_fallback"):
            if leg in routes:
                _independent(routes["tq_more"], routes[leg])
    if "closing_at" in plan:
        _independent(routes["context"], routes["reference"])
        if "reference_fallback" in routes:
            _independent(routes["context"], routes["reference_fallback"])
    if "fallback" in routes:
        _independent(routes["primary"], routes["fallback"])


def _independent(left, right):
    def names(route):
        return {_source_id(route[k]) for k in ("source", "upstream")}

    def endpoint(route):
        url = urlsplit(route["url"])
        return url.scheme, url.hostname.rstrip("."), url.port or 443, normpath(url.path)

    _check(not names(left) & names(right) and endpoint(left) != endpoint(right),
           "两路不可共用来源、上游或同一请求入口")


class _Limited(ConnectionRefusedError):
    """HTTP throttling applies to the upstream, including other route names."""
    def __init__(self, value, *, retry=0, denied=False):
        super().__init__()
        self.value = value
        self.retry = retry
        self.denied = denied

    def until(self, now, minimum):
        due = now + timedelta(seconds=max(minimum, self.retry or 0))
        if self.value:
            with suppress(TypeError, ValueError, OverflowError):
                retry = (now + timedelta(seconds=int(self.value)) if self.value.isdigit()
                         else parsedate_to_datetime(self.value))
                return max(due, retry)
        return due


def _response_body(res, limit, content_type, allow_error):
    _check((res.status == 200 or allow_error)
           and res.headers.get_content_type() == content_type
           and not res.getheader("Content-Encoding"), "行情服务未返回可核对的原件")
    lengths = res.headers.get_all("Content-Length", [])
    _check((not lengths and res.chunked) or (len(lengths) == 1 and not res.chunked
           and lengths[0].isdigit() and 0 < int(lengths[0]) <= limit), "响应大小或封装无效")
    raw = res.read(limit + 1)
    _check(0 < len(raw) <= limit and (not lengths or len(raw) == int(lengths[0])),
           "采集响应超限或截断")
    return raw


def _tq_request(wire, entities, request_id, day, fields=None):
    # Only enumerated local read operations. No free-form client commands.
    _check(isinstance(entities, list) and entities and len(entities) == len(set(entities))
           and all(re.fullmatch(r"(?:SH:stock:(?:60[0-9]|688)|SZ:stock:(?:00|30)[0-9])[0-9]{3}", e)
                   for e in entities), "通达信请求须为已核实的沪深 A 股")
    codes = [e[-6:]+"."+e[:2] for e in entities]
    if wire == "tdx-tq-more":
        _check(len(codes) <= 100 and fields and set(fields) <= TQ_MORE.keys(),
               "通达信扩展字段或数量超过本机可核验范围")
        return dict(id=request_id, method="get_more_info_batch", params=dict(
            stock_list=codes, field_list=["HqDate", *fields], return_df=False))
    if wire == "tdx-tq-day":
        _check(len(codes) <= 100, "日线单批超过本机可核验范围")
        return dict(id=request_id, method="get_market_data", params=dict(
            stock_list=codes, count=1, period="1d", end_time=day.replace("-", ""),
            dividend_type="none", fill_data=False))
    _check(wire == "tdx-tq-pricevol", "未核准的通达信本机取数类型")
    return dict(id=request_id, method="get_pricevol", params=dict(stock_list=codes))


def _tq_result(data, expected, route):
    from .quote_rows import tq_success
    _check(isinstance(data, dict) and data.get("id") == expected and type(data["id"]) is int,
           "通达信本机请求与返回不匹配")
    error = data.get("error")
    # A JSON-RPC error can arrive over HTTP 200. Only the exact unsupported
    # method response, with no payload of any kind, can drop this supplement.
    if (route.get("format") == "tdx-tq-more" and data.keys() - {"jsonrpc"} == {"id", "error"}
            and data.get("jsonrpc", "2.0") == "2.0" and isinstance(error, dict)
            and error.keys() - {"data"} == {"code", "message"} and error.get("data") is None
            and type(error["code"]) is int and error["code"] == -32601 and _text(error["message"])):
        raise TQMethodUnavailable("通达信未提供可选补数接口")
    _check(not error and isinstance(data.get("result"), dict), "通达信本机请求与返回不匹配")
    result = data["result"]
    if (route.get("format") == "tdx-tq-more" and isinstance(result.get("ErrorId"), str)
            and result["ErrorId"] not in ("", "0") and result.get("Value") in (None, {})
            and result.keys() <= {"ErrorId", "ErrorInfo", "ErrorMsg", "Value"}):
        # This optional operation returned only a client error. A malformed
        # or contradictory data-bearing response must still fail validation.
        raise ConnectionRefusedError("通达信未提供本次扩展字段")
    _check(tq_success(result, route) and result.get("has_more", False) is False,
           "通达信本机返回失败或仍有分页")
    return result.get("Value", result)


def _hint_retry(value):
    if not isinstance(value, dict) or "retry_after_s" not in value:
        return 0
    seconds = value["retry_after_s"]
    return seconds if type(seconds) is int and 0 < seconds <= 86400 else None


def _public_connection(url, timeout):
    """Use the system HTTPS route for the two anonymous public reads only."""
    _check(url.geturl() in ("https://api.ashareapi.com/v1/quote",
                            "https://api.ashareapi.com/v1/changedist"), "低频观察地址未核准")
    proxies = getproxies_environment()
    proxy = proxies.get("https")
    if not proxy or proxy_bypass_environment(url.hostname + ":443", proxies):
        return HTTPSConnection(url.hostname, url.port, timeout=timeout)
    # CONNECT transports only the official host name. HTTPS, certificate
    # verification and the actual request still terminate at the approved host.
    target = urlsplit(proxy)
    _check(proxy.isascii() and proxy.isprintable() and target.scheme == "http"
           and target.hostname and target.username is None
           and target.path in ("", "/") and not target.query and not target.fragment
           and target.port != 0, "系统网络设置不适用于匿名行情")
    client = HTTPSConnection(target.hostname, target.port or 80, timeout=timeout)
    client.set_tunnel(url.hostname, 443)
    return client


def _connect_before(client, remaining):
    """Bound DNS, tunnel and TLS setup. Only the caller can send the GET."""
    if remaining <= 0:
        raise TimeoutError()
    abandoned = Event()
    errors = []

    def connect():
        try:
            client.connect()
        except Exception as exc:
            errors.append(exc)
        finally:
            if abandoned.is_set():
                client.close()

    attempt = Thread(target=connect, daemon=True)
    attempt.start()
    attempt.join(remaining)
    if attempt.is_alive():
        abandoned.set()
        raise TimeoutError()
    if errors:
        raise errors[0]


def _download(url, query, timeout, limit, *, api_key=None, content_type="application/json",
              tq=None, hint=False, before_send=None):
    if api_key is not None:
        from .ths_schedule import ENDPOINTS
        from .tickflow import URL
        _check(url.geturl() == URL if hint else url.geturl() in ENDPOINTS.values(), "带凭据的请求地址未核准")
    start = monotonic()
    connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
    public = hint and url.scheme == "https" and api_key is None
    if public:
        _check(api_key is None and tq is None, "外部观察只允许匿名读取")
        client = _public_connection(url, timeout)
    else:
        client = connection(url.hostname, url.port, timeout=timeout)
    timer = None
    limited = False
    try:
        try:
            if (hint or api_key is not None) and url.scheme == "https":
                _connect_before(client, timeout - (monotonic() - start))
            else:
                client.connect()
        except ConnectionRefusedError as exc:
            raise OSError("无法连接已登记来源") from exc
        sock = client.sock

        def cancel():
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        if before_send:
            # Even an unauthenticated request carries a private query. Recheck
            # the owner, grant and time window after connection setup.
            before_send()
        remaining = timeout - (monotonic() - start)
        if remaining <= 0:
            raise TimeoutError()
        # A per-read socket timeout alone would allow a trickle response forever.
        timer = Timer(remaining, cancel)
        timer.start()
        headers = {"Accept": content_type, "Cache-Control": "no-cache", "Connection": "close"}
        if api_key is not None:
            headers["X-api-key"] = api_key
        if tq is not None:
            _check(url.geturl() == _TQ_URL and api_key is None, "通达信只读调用不允许转发")
            headers["Content-Type"] = "application/json"
            body = _tq_request(*tq)
            client.request("POST", "/", body=_canonical(body).encode(), headers=headers)
        else:
            client.request("GET", url.path + ("?" + urlencode(query, doseq=True) if query else ""), headers=headers)
        with client.getresponse() as res:
            delay = res.getheader("Retry-After")
            if (tq and tq[0] == "tdx-tq-more" and res.status in (404, 405, 501)
                    and not res.headers.get_all("Transfer-Encoding")
                    and res.headers.get_all("Content-Length", []) in ([], ["0"])
                    and not res.read(1)):
                # A local client may support day bars but lack the optional
                # method. Never discard a body or waive the price leg itself.
                if delay:
                    raise _Limited(delay)
                raise TQMethodUnavailable("通达信未提供可选补数接口")
            denied = hint and api_key is not None and res.status in (401, 403)
            if hint and (denied or delay or res.status in (429, 502, 503, 504)):
                retry = 0
                with suppress(ValueError, HTTPException, OSError, RecursionError):
                    retry = _hint_retry(decode(_response_body(res, limit, content_type, True)))
                # Even an unreadable or truncated body cannot cancel a hold.
                if denied or res.status == 429 or delay or retry != 0:
                    raise _Limited(delay, retry=retry, denied=denied)
            if res.status in (502, 503, 504) and delay:
                raise _Limited(delay)
            if res.status == 429 and api_key is None and not hint:
                raise _Limited(delay)
            if api_key is not None and (res.status in (401, 403) or res.status >= 500):
                return res.status, b"{}"
            if res.status in (502, 503, 504):
                raise OSError("采集服务暂不可用")
            try:
                raw = _response_body(res, limit, content_type, api_key is not None and 400 <= res.status < 500)
            except (ValueError, HTTPException, OSError) as exc:
                if res.status == 429:
                    raise _Limited(delay) from exc
                raise
            if res.status == 429:
                # Native envelopes distinguish a short wait from a daily stop.
                return res.status, raw, delay
            if hint:
                # Degraded HTTP 200 responses can also carry cooldowns.
                retry = _hint_retry(decode(raw))
                if retry != 0:
                    raise _Limited(None, retry=retry)
            return raw if api_key is None else (res.status, raw)
    except _Limited:
        # A missed delivery deadline invalidates the data, never the hold.
        limited = True
        raise
    except HTTPException as exc:
        raise ValueError("采集协议不符") from exc
    finally:
        if timer:
            timer.cancel()
        client.close()
        if not limited and monotonic() - start >= timeout:
            raise TimeoutError()


def _shared_budgets(saved):
    """A renamed provider must not regain quota or lose its last request time."""
    result = {}
    for name, prior in saved.items():
        key = _source_id(name)
        usage = result.setdefault(key, dict(count=0))
        usage["count"] += prior["count"]
        for field in ("last", "retry_at"):
            if field in prior and (field not in usage or
                    parse_timestamp(prior[field]) > parse_timestamp(usage[field])):
                usage[field] = prior[field]
        if prior.get("paused"):
            usage["paused"] = prior["paused"]
        if prior.get("reserved"):
            usage["reserved"] = True
    return result


class Reader:
    """One per day and database, under the scheduler lock. Reserve before I/O.

    The private quota and first-receipt journal stays outside business rollbacks.
    Responses never supply endpoints, permissions, budgets or the decision clock.
    """
    def __init__(self, db, plan, clock, current=None):
        from .quote_check import QuoteCheck
        # Only the interactive scheduler can supply this immutable capability.
        # A JSON profile always goes through the full collection contract.
        self._one_quote = plan if type(plan) is QuoteCheck else None
        if self._one_quote:
            _check(callable(current), "临时核对须绑定本人身份及授权状态")
            plan = self._one_quote.settings()
            for route in plan["routes"].values():
                _endpoint(route, set(plan["sources"]))
        else:
            validate(plan)
        self.clock, self.plan, self.current = clock, plan, current
        now = clock()
        self.day = now.astimezone(CHINA).date().isoformat()
        self._valid(now)
        self.path = runtime(db) / (db.name + ".collection")
        self.state = dict(day=self.day, config=_fingerprint(plan), budgets={}, receipts={}, jobs={})
        if self.path.exists() or self.path.is_symlink():
            record = decode(private_read(self.path))
            saved = record["state"]
            _check(record["digest"] == _fingerprint(saved) and saved["day"] <= self.day
                   and _utc(now) >= saved["at"], "采集记录损坏或时间回拨")
            if saved["day"] == self.day:
                _check(saved["config"] == self.state["config"], "同日配置或许可已变更，暂停自动采集")
                self.state = dict(saved, budgets=_shared_budgets(saved["budgets"]))
                for provider in ("ashareapi", "tickflow"):
                    usage = self.state["budgets"].get(provider, {})
                    if not usage.pop("reserved", False):
                        continue
                    # A stop between reservation and receipt leaves both the
                    # actual send time and any upstream response uncertain.
                    usage["last"] = _utc(now)
                    pending = self.state.pop("hint_pending", None)
                    after = self.state.setdefault("hint_after", {})
                    # Older reservations didn't identify the interrupted call.
                    for symbol in [pending] if pending else after:
                        after[symbol] = _utc(now + timedelta(minutes=5))
                    self.save()
            else:
                # Preserve the source cutoffs, per-leg first receipt and quota
                # audit alongside that day's immutable response bodies.
                if plan.get("observation_only") and saved["config"] == self.state["config"]:
                    self.state["observations"] = saved.get("observations", {})
                if "event_cursor" in saved:
                    self.state["event_cursor"] = saved["event_cursor"]
                # Midnight resets the daily quota, never a minimum request interval.
                for key, usage in _shared_budgets(saved["budgets"]).items():
                    if "last" in usage:
                        kept = self.state["budgets"][key] = dict(count=0, last=usage["last"])
                        if usage.get("reserved"):
                            kept["reserved"] = True
                        if "retry_at" in usage and parse_timestamp(usage["retry_at"]) > now:
                            kept["retry_at"] = usage["retry_at"]
                events = saved["jobs"].get("events", {})
                if (saved["config"] == self.state["config"] and "next" in events
                        and parse_timestamp(events["next"]) > now):
                    self.state["jobs"]["events"] = events
                archive = self.path.with_name(self.path.name + "." + saved["day"])
                if archive.exists():
                    _check(decode(private_read(archive)) == record, "历史采集记录冲突")
                else:
                    _replace(archive, _canonical(record).encode())

    def checked_time(self):
        now = self.clock()
        self._valid(now)
        return now

    def _valid(self, now):
        if self.current:
            _check(self.current(), "采集配置或许可已变更")
        _check(now.utcoffset() is not None and now.astimezone(CHINA).date().isoformat() == self.day
               and parse_timestamp(self.plan["valid_from"]) <= now < parse_timestamp(self.plan["valid_until"]),
               "不在本次获准采集日期或有效期内")

    def save(self):
        at = _utc(self.clock())
        _check(at >= self.state.get("at", at), "本机时钟回拨，暂停采集")
        self.state["at"] = at
        _replace(self.path, _canonical(dict(state=self.state, digest=_fingerprint(self.state))).encode())

    def request(self, kind, mode, *, _hint_deadline=None, _sweep_at=None, **filters):
        return self._read_route(kind, mode, filters, hint_deadline=_hint_deadline, sweep_at=_sweep_at)[1:]

    def _read_route(self, kind, mode, filters, *, native=None, switch=True, slot=None, hint_deadline=None,
                    sweep_at=None):
        plan = self.plan
        if self._one_quote:
            self._one_quote.guard(plan, kind, mode, filters, native)
        backup = kind + "_fallback"
        can_switch = (switch and native is None and mode == "daily" and kind in ("daily", "reference")
                      and backup in plan["routes"])
        if can_switch and (pinned := self.state.get("pinned_legs", {}).get(kind)):
            _check(pinned in (kind, backup), "已到件的来源路径不符")
            if pinned == backup:
                return self._read_route(pinned, mode, filters)
            can_switch = False
        route = plan["routes"][kind]
        url = _endpoint(route, set(plan["sources"]))
        now = self.clock()
        self._valid(now)
        if route.get("format") == "tdx-tq-more":
            local = now.astimezone(CHINA)
            _check(kind == "tq_more" and mode == "daily" and (local.hour, local.minute) >= (15, 30),
                   "通达信扩展字段只在盘后最终统计时段读取")
        key = _source_id(route["upstream"])
        used = self.state["budgets"].setdefault(key, dict(count=0))
        if native is not None:
            url, query = native
        hint = kind in HINTS
        tickflow = kind == "tickflow_hint"
        cooldown = timedelta(seconds=30) if tickflow else timedelta(minutes=5)
        if hint_deadline is not None:
            _check(hint and url.scheme == "https" and hint_deadline.utcoffset() is not None
                   and now < hint_deadline,
                   "仅官方低频观察可分配空闲请求预算")
        if hint and url.scheme == "https":
            _check(hint_deadline is not None, "官方低频观察须经调度空闲窗口")
            _check(plan["timeout_ms"] >= 1000 and hint_deadline >= now + timedelta(seconds=1),
                   "附加观察空闲预算不足")
        if hint:
            _check(native is None and mode == "intraday" and filters["phase"] in ("上午连续竞价", "下午连续竞价"),
                   "附加观察限连续竞价期间的获准请求")
            query = {}
            symbol = "changedist"
            if tickflow:
                from .tickflow import query_for
                query = query_for(filters.get("entity_id"))
                symbol = "tickflow:" + query["symbols"]
            elif kind == "quote_hint":
                from .quote_rows import hint_code
                symbol = hint_code(filters.get("entity_id"))
                query["code"] = symbol
            else:
                _check("entity_id" not in filters, "涨跌分布无证券参数")
            after = self.state.setdefault("hint_after", {})
            if symbol in after and now < parse_timestamp(after[symbol]):
                raise RequestPending(parse_timestamp(after[symbol]))
        if used.get("paused") or used["count"] >= route["daily_limit"]:
            if can_switch:
                return self._read_route(backup, mode, filters)
            raise ConnectionRefusedError()
        if used.get("retry_at") and now < parse_timestamp(used["retry_at"]):
            if can_switch:
                return self._read_route(backup, mode, filters)
            raise RequestPending(parse_timestamp(used["retry_at"]), limited=True)
        if used.pop("reserved", False):
            # Interrupted between reservation and reply. The reservation
            # cannot tell us when the request actually went out.
            used["last"] = _utc(now)
            self.save()
        if "last" in used:
            due = parse_timestamp(used["last"]) + timedelta(milliseconds=route["min_interval_ms"])
            if now < due:
                # An ordinary scheduling interval is neither upstream failure
                # nor permission to spend a backup request.
                raise RequestPending(due)
        if self._one_quote:
            secret = self._one_quote.credential()
            now = self.checked_time()
        elif native is not None:
            from .ths_schedule import credential
            secret = credential(plan)
        elif tickflow:
            from .tickflow import credential
            secret = credential(plan)
        if hint or sweep_at is not None:
            previous_usage = used.copy()
        if sweep_at is not None:
            from .session import _market_slot
            sweep = self.state["market_sweep"]
            _check(mode == "intraday" and kind in ("primary", "fallback")
                   and _market_slot(plan["intraday"]["refresh"], now) == sweep_at
                   and sweep["at"] == _utc(sweep_at), "当前不在已核准的全市场轮次内")
            keys = ["*"] if route.get("format") == "akshare-spot-em" else filters["entity_id"]
            assigned = sweep.setdefault(kind, {})
            _check(keys and assigned.keys().isdisjoint(keys), "本轮已预留该组行情请求")
            # The quota journal survives both process restart and DB rollback.
            # A reservation is a spending limit, never a coverage receipt.
            # False means an attempt only. A validated receipt can later
            # suppress also the other route, even after a business rollback.
            assigned.update(dict.fromkeys(keys, False))
        if hint:
            previous_due = after.get(symbol)
            self.state["hint_pending"] = symbol
        used.update(count=used["count"] + 1, last=_utc(now))
        if route["min_interval_ms"]:
            used["reserved"] = True
        if hint:
            after[symbol] = _utc(now + cooldown)
        self.save()
        if native is None and not hint:
            query = dict(trade_date=self.day, batch_id=plan["batch_id"], mode=mode, **filters)
        sent = self.clock()
        if sweep_at is not None and _market_slot(plan["intraday"]["refresh"], sent) != sweep_at:
            # A busy disk must not let a missed sweep buy a second batch in
            # the following slot. No request was started.
            self.state["budgets"][key] = previous_usage
            for entity in keys:
                del assigned[entity]
            self.save()
            raise RequestPending(sent)
        if hint_deadline is not None and sent + timedelta(seconds=1) > hint_deadline:
            # The private journal write consumed the window. We know that
            # no connection has been attempted. Restore both reservations.
            self.state["budgets"][key] = previous_usage
            self.state.pop("hint_pending")
            if previous_due is None:
                after.pop(symbol)
            else:
                after[symbol] = previous_due
            self.save()
            raise RequestPending(hint_deadline)
        self._valid(sent)
        if mode == "intraday":
            from .session import market_phase
            phase = market_phase(sent)
            _check(phase == filters["phase"] and phase not in ("午休", "收盘及盘后")
                   and (phase != "盘前" or kind == "context"), "发出前盘中阶段已变化")
        if kind == "events" or filters.get("market_observation"):
            from .auto_events import next_events
            _check(next_events(plan, sent, {}) == sent, "发出前已过公告订阅时段")
        end = parse_timestamp(plan["valid_until"])
        if kind == "study":
            end = min(end, parse_timestamp(plan["study"]["grant"]["valid_until"]))
        _check(sent < end, "取数前授权已到期")
        timeout = min(plan["timeout_ms"]/1000, (end - sent).total_seconds())
        if hint:
            if hint_deadline is not None:
                timeout = min(timeout, HINT_DIRECT_MAX_SECONDS, (hint_deadline - sent).total_seconds())
            else:
                timeout = min(HINT_TIMEOUT_SECONDS, timeout)
        # Only switch when a whole leg is unavailable. Never retry a local
        # journal failure, invalid document or conflicting price via another source.
        def before_send():
            current = self.checked_time()
            _check(current >= sent, "建连期间时钟回拨")
            if (current - sent).total_seconds() >= timeout:
                raise TimeoutError()
            if mode == "intraday":
                _check(market_phase(current) == phase, "建连期间交易阶段已变化")
            if kind == "events" or filters.get("market_observation"):
                _check(next_events(plan, current, {}) == current, "建连期间已过公告订阅时段")

        failure = delay = None
        try:
            if native is not None:
                status, raw, *delays = _download(url, query, timeout, plan["max_bytes"],
                                                api_key=secret, before_send=before_send)
                if status == 429:
                    delay = _Limited(delays[0] if delays else None)
                _check(secret.encode("ascii") not in raw, "原件包含受保护信息")
            elif tickflow:
                status, raw, *delays = _download(url, query, timeout, plan["max_bytes"], api_key=secret,
                                                hint=True, before_send=before_send)
                if status in (401, 403):
                    raise _Limited(delays[0] if delays else None, denied=True)
                _check(status == 200 and secret.encode("ascii") not in raw, "TickFlow 回包状态或凭据回显不符")
                value = decode(raw)
                _check(secret not in _canonical(value), "拒绝保存回显凭据的响应")
            elif hint:
                raw = _download(url, query, timeout, plan["max_bytes"], hint=True, before_send=before_send)
                value = decode(raw)
            elif route.get("format") in _TQ:
                request_id = used["count"]
                tq = (route["format"], filters["entity_id"], request_id, self.day)
                if route["format"] == "tdx-tq-more":
                    tq += (route["fields"],)
                raw = _download(url, {}, timeout, plan["max_bytes"], tq=tq, before_send=before_send)
            elif route.get("format") in _RAW:
                raw = _download(url, query, timeout, plan["max_bytes"], content_type=_RAW[route["format"]],
                                before_send=before_send)
            else:
                raw = _download(url, query, timeout, plan["max_bytes"], before_send=before_send)
        except OSError as exc:
            failure = exc
            if isinstance(exc, _Limited):
                delay = exc
        finally:
            received = self.clock()
            # Reservation I/O is never part of the provider's minimum gap.
            # Conservatively wait from the end of the actual network attempt.
            reserved = used.pop("reserved", False)
            if reserved:
                used["last"] = _utc(received)
            if hint:
                self.state.pop("hint_pending", None)
                after[symbol] = _utc(received + cooldown)
            if delay:
                used["retry_at"] = _utc(delay.until(received, plan["retry_seconds"]))
                # A credential refusal stops this provider for the day even if
                # a shorter throttle accompanied it. Longer holds survive midnight.
                if delay.denied:
                    used["paused"] = "denied"
                elif delay.retry is None:
                    used["paused"] = True
            if reserved or delay:
                self.save()
        if failure is not None:
            if can_switch:
                return self._read_route(backup, mode, filters)
            if not isinstance(failure, (ConnectionError, TimeoutError)):
                raise ConnectionError("行情服务暂不可达") from failure
            raise failure
        self._valid(received)
        _check(received >= sent, "行情回应时本机时间回拨")
        if (received - sent).total_seconds() >= timeout:
            raise TimeoutError()
        if native is not None:
            try:
                body = decode(raw)
            except (ValueError, RecursionError):
                if status == 429:
                    raise ConnectionRefusedError() from None
                raise
            _check(secret not in _canonical(body), "拒绝保存回显凭据的响应")
            return status, body, received, raw
        if hint:
            return kind, value, received, raw
        if route.get("format") == "tdx-tq-pricevol":
            return kind, _tq_result(decode(raw), request_id, route), received, raw
        leg = kind.removesuffix("_fallback")
        if mode == "daily" and leg in ("daily", "reference") and leg + "_fallback" in plan["routes"]:
            # A delivered but invalid document must never become a usable
            # alternate just because the primary quota expires on retry.
            pins = self.state.setdefault("pinned_legs", {})
            _check(pins.setdefault(slot or leg, kind) == kind, "已到件的来源不允许切换")
            self.save()
        if route.get("format") in ("tdx-tq-day", "tdx-tq-more"):
            _tq_result(decode(raw), request_id, route)
        return kind, raw if route.get("format") in _RAW else decode(raw), received, raw

    def once(self, kind, verify, *, with_route=False, load=None, binary=False):
        """Keep an accepted leg across retries, including the first local receipt."""
        if kind == "daily_inputs" and getattr(self, "close_stage", None) == "daily":
            self.close_stage = "daily_inputs"

        def check(value, received, selected):
            if with_route:
                _check(selected in (kind, kind + "_fallback"), "日线原件路径不符")
                return verify(value, received, self.plan["routes"][selected])
            return verify(value, received)

        path = self.path.with_name(self.path.name + "." + self.day + "." + kind)
        records = self.state["receipts"]
        def parts():
            # A normalized leg cannot outlive the raw receipts it depends on.
            prefixes = (kind + "-part-", kind + "_fallback-part-")
            if kind == "daily":
                prefixes += ("ths-", "proof-", "daily_inputs")
            return {key: entry for key, entry in records.items() if key.startswith(prefixes)}

        if kind in records:
            raw = private_read(path)
            _check(sha256(raw).hexdigest() == records[kind]["digest"], "采集原件摘要不符")
            received = parse_timestamp(records[kind]["at"])
            self._valid(received)
            _check(received <= self.clock(), "原件尚未收到")
            if with_route and load:
                original = parts()
                if "parts_digest" in records[kind]:
                    _check(_fingerprint(original) == records[kind]["parts_digest"], "原件分组索引不符")
                for key, part in original.items():
                    _check("/" not in key and parse_timestamp(part["at"]) <= received, "分组首收时刻或标识不符")
                    part_path = self.path.with_name(self.path.name + "." + self.day + "." + key)
                    _check(sha256(private_read(part_path)).hexdigest() == part["digest"], "分组原件摘要不符")
            return check(raw if binary else decode(raw), received, records[kind].get("route", kind))
        query = {"closing": 1} if kind == "context" and "closing_at" in self.plan else {}
        selected, value, received, raw = load() if load else self._read_route(kind, "daily", query)
        result = check(value, received, selected)
        _replace(path, raw)
        records[kind] = dict(at=_utc(received), digest=sha256(raw).hexdigest())
        if with_route and load:
            records[kind]["parts_digest"] = _fingerprint(parts())
        if selected != kind:
            records[kind]["route"] = selected
        self.save()
        return result
