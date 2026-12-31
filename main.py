#!/usr/bin/env python3
"""make.fun 量化比赛策略机器人（predicted.gg 模拟盘）。

三袖组合（改编自用户币安模拟盘，独立成包，只用标准库）：
  1. EMA 趋势袖：EMA20>EMA50 且收盘>EMA200 做多，镜像做空。
  2. Connors RSI(2) 均值回归袖：趋势袖空仓时才启用，
     EMA200 上方 RSI2<10 抄底、站上 SMA5 退出；下方镜像。
  3. Bollinger(20,2) 均值回归袖：前两袖都空仓时才启用，
     EMA200 上方跌破下轨买入、回到中轨退出；下方镜像。
外加波动率目标缩放（只缩不放大）与保守仓位上限，适配
风险调整收益评分（重罚大波动）。

行情：币安公开接口 data-api.binance.vision 的 1 小时 K 线（无需 key）。
下单：predicted.gg 模拟盘 API，key 只从环境变量 PREDICTED_API_KEY 读取。
默认 dry-run，只打印拟下单；加 --execute 才真正发单。
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------- 配置

# predicted.gg 永续合约只上架 11 个标的（2026-12-31 核实）；去掉用户不要的 SOL，
# 其余 10 个全用。LINK/AVAX/LTC 在该平台没有永续合约。
COINS = ["BTC", "ETH", "XRP", "DOGE", "ADA",
         "AAVE", "NEAR", "HYPE", "UNI", "ZEC"]  # 用户明确不要 BNB 和 SOL

BINANCE_BASE = "https://data-api.binance.vision"
PREDICTED_BASE = "https://predicted.gg"

EMA_FAST, EMA_SLOW, EMA_LONG = 20, 50, 200
KLINE_INTERVAL = "1h"
KLINE_LIMIT = 300

BASE_WEIGHT = 0.06          # 单标的基础权重（占权益比例）
SLEEVE_FACTOR = {"趋势": 1.0, "Connors RSI2": 0.7, "Bollinger": 0.5}
MAX_SYMBOL_WEIGHT = 0.15    # 单标的上限
MAX_DIRECTION_WEIGHT = 0.35  # 同方向（多头合计 / 空头合计）上限
MAX_GROSS_WEIGHT = 0.50     # 总名义仓位上限
VOL_TARGET = 0.005          # BTC 1 小时收益波动率目标 0.5%
VOL_WINDOW = 60             # 用最近 60 根 1 小时 K 线估波动
VOL_SCALE_FLOOR = 0.25      # 缩放下限，避免完全不交易
STOP_LOSS_PCT = 0.03        # 单笔止损约 3%
STOP_COOLDOWN_HOURS = 6     # 止损后同方向冷却小时数
REBALANCE_THRESHOLD = 0.015  # 权重差额小于权益 1.5% 不调仓，省手续费
MAX_ORDER_WEIGHT = 0.20     # 单笔订单上限（平台开仓上限 25%，留余量）
ASSUMED_EQUITY = 100_000.0  # 无 key dry-run 时的假设权益（模拟账户起始值）

STATE_PATH = Path(__file__).with_name("state.json")
CLIENT_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,64}$")


def predicted_symbol(coin: str) -> str:
    return f"{coin}-PERP.HYPERLIQUID"


def binance_symbol(coin: str) -> str:
    return f"{coin}USDT"


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- 指标

def ema_series(values, period):
    out = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1.0)
    prev = sum(values[:period]) / period
    out[period - 1] = prev
    for i in range(period, len(values)):
        prev = values[i] * k + prev * (1.0 - k)
        out[i] = prev
    return out


def rsi_series(values, period=14):
    out = [None] * len(values)
    if len(values) <= period:
        return out
    ag = sum(max(values[i] - values[i - 1], 0.0)
             for i in range(1, period + 1)) / period
    al = sum(max(values[i - 1] - values[i], 0.0)
             for i in range(1, period + 1)) / period

    def f(a, b):
        return 100.0 if b == 0 else 100.0 - 100.0 / (1.0 + a / b)

    out[period] = f(ag, al)
    for i in range(period + 1, len(values)):
        d = values[i] - values[i - 1]
        ag = (ag * (period - 1) + max(d, 0.0)) / period
        al = (al * (period - 1) + max(-d, 0.0)) / period
        out[i] = f(ag, al)
    return out


def sma_series(values, period):
    out = [None] * len(values)
    total = 0.0
    for i, v in enumerate(values):
        total += v
        if i >= period:
            total -= values[i - period]
        if i >= period - 1:
            out[i] = total / period
    return out


def signal_for_closes(closes):
    """对一串收盘价逐根推进三袖状态，返回最后一根的信号。

    返回 dict：direction(+1/-1/0)、source、close 及主要指标值。
    """
    ef = ema_series(closes, EMA_FAST)
    es = ema_series(closes, EMA_SLOW)
    el = ema_series(closes, EMA_LONG)
    r2 = rsi_series(closes, 2)
    sma5 = sma_series(closes, 5)
    mid = sma_series(closes, 20)
    connors = bollinger = 0
    desired, source = 0, "空仓"
    for i, close in enumerate(closes):
        if None not in (el[i], r2[i], sma5[i]):
            if connors == 0:
                if close > el[i] and r2[i] < 10:
                    connors = 1
                elif close < el[i] and r2[i] > 90:
                    connors = -1
            elif connors == 1 and close > sma5[i]:
                connors = 0
            elif connors == -1 and close < sma5[i]:
                connors = 0
        if mid[i] is not None and el[i] is not None and i >= 19:
            var = sum((v - mid[i]) ** 2 for v in closes[i - 19:i + 1]) / 20
            sd = var ** 0.5
            if bollinger == 0:
                if close > el[i] and close < mid[i] - 2 * sd:
                    bollinger = 1
                elif close < el[i] and close > mid[i] + 2 * sd:
                    bollinger = -1
            elif bollinger == 1 and close >= mid[i]:
                bollinger = 0
            elif bollinger == -1 and close <= mid[i]:
                bollinger = 0
        if None in (ef[i], es[i], el[i]):
            desired, source = 0, "空仓"
        elif ef[i] > es[i] and close > el[i]:
            desired, source = 1, "趋势"
        elif ef[i] < es[i] and close < el[i]:
            desired, source = -1, "趋势"
        elif connors != 0:
            desired, source = connors, "Connors RSI2"
        elif bollinger != 0:
            desired, source = bollinger, "Bollinger"
        else:
            desired, source = 0, "空仓"
    return {
        "direction": desired,
        "source": source,
        "close": closes[-1] if closes else None,
        "ema_fast": ef[-1], "ema_slow": es[-1], "ema_long": el[-1],
        "rsi2": r2[-1],
    }


def realized_vol(closes, window=VOL_WINDOW):
    """最近 window 根 K 线的对数收益标准差（每根）。"""
    if len(closes) < window + 1:
        window = len(closes) - 1
    if window < 2:
        return None
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(len(closes) - window, len(closes))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return var ** 0.5


def vol_scale(btc_closes):
    """波动率目标缩放：只缩不放大，下限 VOL_SCALE_FLOOR。"""
    vol = realized_vol(btc_closes)
    if not vol:
        return 1.0, vol
    return max(VOL_SCALE_FLOOR, min(1.0, VOL_TARGET / vol)), vol


# ---------------------------------------------------------------- 仓位

def compute_target_weights(signals, scale):
    """signals: {coin: signal dict} -> {coin: 目标权重（带符号）}。

    依次施加：单标的上限 -> 同方向上限 -> 总仓位上限。
    """
    weights = {}
    for coin, sig in signals.items():
        w = (sig["direction"] * BASE_WEIGHT
             * SLEEVE_FACTOR.get(sig["source"], 0.0) * scale)
        w = max(-MAX_SYMBOL_WEIGHT, min(MAX_SYMBOL_WEIGHT, w))
        weights[coin] = w
    for sign in (1, -1):
        total = sum(w for w in weights.values() if w * sign > 0)
        if total * sign > MAX_DIRECTION_WEIGHT:
            factor = MAX_DIRECTION_WEIGHT / (total * sign)
            for coin in weights:
                if weights[coin] * sign > 0:
                    weights[coin] *= factor
    gross = sum(abs(w) for w in weights.values())
    if gross > MAX_GROSS_WEIGHT:
        factor = MAX_GROSS_WEIGHT / gross
        for coin in weights:
            weights[coin] *= factor
    return weights


def apply_stop_losses(weights, prices, state, now_ts):
    """止损与冷却：入场后逆向 >=3% 则目标归零并进入冷却。

    state 结构：{coin: {"entry_price": float, "direction": int,
                        "cooldown_until": float, "cooldown_direction": int}}
    返回 (调整后 weights, 说明列表)。state 原地更新（调用方决定是否落盘）。
    """
    notes = []
    for coin in list(weights):
        w = weights[coin]
        price = prices.get(coin)
        st = state.get(coin, {})
        if w == 0 or price is None:
            continue
        direction = 1 if w > 0 else -1
        # 冷却期内不重开同方向
        if (st.get("cooldown_direction") == direction
                and now_ts < st.get("cooldown_until", 0)):
            weights[coin] = 0.0
            notes.append(f"{coin} 止损冷却中，本轮不开仓")
            continue
        entry = st.get("entry_price")
        if entry and st.get("direction") == direction:
            adverse = (entry - price) / entry * direction
            if adverse >= STOP_LOSS_PCT:
                weights[coin] = 0.0
                st["cooldown_until"] = now_ts + STOP_COOLDOWN_HOURS * 3600
                st["cooldown_direction"] = direction
                st.pop("entry_price", None)
                st.pop("direction", None)
                state[coin] = st
                notes.append(
                    f"{coin} 触发止损（入场 {entry:.4g} -> 现价 {price:.4g}，"
                    f"逆向 {adverse * 100:.1f}%），目标归零，冷却 "
                    f"{STOP_COOLDOWN_HOURS} 小时")
    return weights, notes


def update_entry_state(weights, prices, state):
    """目标非零且无入场记录（或方向翻转）时记录入场价；目标归零则清除。"""
    for coin, w in weights.items():
        st = state.setdefault(coin, {})
        if w == 0:
            st.pop("entry_price", None)
            st.pop("direction", None)
        else:
            direction = 1 if w > 0 else -1
            if st.get("direction") != direction or "entry_price" not in st:
                st["entry_price"] = prices.get(coin)
                st["direction"] = direction
    return state


def sanitize_prefix(prefix):
    prefix = re.sub(r"[^A-Za-z0-9._:\-]", "", prefix or "mf1")
    return prefix[:40] or "mf1"


def plan_orders(weights, current_weights, equity, prefix, stamp):
    """由目标权重与当前权重算拟下单列表（纯函数，便于测试）。

    差额小于 REBALANCE_THRESHOLD 不下单；单笔不超过 MAX_ORDER_WEIGHT，
    超出的拆成多笔。client_order_id = <prefix>.<stamp>.<序号><coin>，
    同一小时重跑序号相同，天然幂等。
    """
    orders = []
    seq = 0
    for coin in COINS:
        target = weights.get(coin, 0.0)
        current = current_weights.get(coin, 0.0)
        diff = target - current
        if abs(diff) < REBALANCE_THRESHOLD:
            continue
        remaining = diff
        while abs(remaining) >= REBALANCE_THRESHOLD:
            chunk = max(-MAX_ORDER_WEIGHT, min(MAX_ORDER_WEIGHT, remaining))
            seq += 1
            client_order_id = f"{sanitize_prefix(prefix)}.{stamp}.{seq:02d}{coin}"
            assert CLIENT_ORDER_ID_RE.match(client_order_id), client_order_id
            order = {
                "client_order_id": client_order_id,
                "symbol": predicted_symbol(coin),
                "asset_class": "crypto",
                "side": "buy" if chunk > 0 else "sell",
                "type": "market",
                "time_in_force": "gtc",
                "notional": f"{abs(chunk) * equity:.2f}",
                "_coin": coin,
                "_weight_delta": chunk,
            }
            if target == 0.0:
                order["position_effect"] = "close"
            elif current == 0.0:
                order["position_effect"] = "open"
            orders.append(order)
            remaining -= chunk
    return orders


# ---------------------------------------------------------------- 数据源

def http_json(url, method="GET", body=None, headers=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", "makefun-quant/1.0")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    # 接口偶发响应中断（IncompleteRead 等）：重试几次再放弃。
    # 订单 POST 带幂等 client_order_id，重发同一单不会重复成交。
    last_err = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or attempt == 3:
                raise
            last_err = e
        except (http.client.IncompleteRead, urllib.error.URLError,
                ConnectionError, TimeoutError) as e:
            if attempt == 3:
                raise
            last_err = e
        time.sleep(2 * (attempt + 1))
    raise last_err  # pragma: no cover


def fetch_closes(coin):
    """币安公开 1 小时 K 线收盘价（去掉未收盘的最后一根）。"""
    q = urllib.parse.urlencode({
        "symbol": binance_symbol(coin),
        "interval": KLINE_INTERVAL,
        "limit": KLINE_LIMIT,
    })
    rows = http_json(f"{BINANCE_BASE}/api/v3/klines?{q}")
    now_ms = int(time.time() * 1000)
    closes = [float(r[4]) for r in rows if int(r[6]) <= now_ms]
    if len(closes) < EMA_LONG + 5:
        raise RuntimeError(f"{coin} K 线不足：{len(closes)} 根")
    return closes


class PredictedClient:
    """predicted.gg 模拟盘 API。key 只从环境变量读，绝不落盘。"""

    def __init__(self, api_key):
        self.api_key = api_key

    def _call(self, method, path, body=None):
        return http_json(PREDICTED_BASE + path, method=method, body=body,
                         headers={"Authorization": f"Bearer {self.api_key}"})

    @staticmethod
    def _unwrap(payload, *keys):
        if isinstance(payload, dict):
            for k in keys:
                if k in payload:
                    return payload[k]
            if "data" in payload:
                return payload["data"]
        return payload

    def account(self):
        payload = self._call("GET", "/v1/account")
        acct = self._unwrap(payload, "account")
        return acct if isinstance(acct, dict) else {}

    def positions(self):
        payload = self._call("GET", "/v1/positions")
        pos = self._unwrap(payload, "positions", "items")
        return pos if isinstance(pos, list) else []

    def place_order(self, order):
        body = {k: v for k, v in order.items() if not k.startswith("_")}
        return self._call("POST", "/v1/orders", body=body)


def current_weights_from_positions(positions, equity):
    """把持仓列表换算成 {coin: 带符号权重}，只认本策略的标的。"""
    by_symbol = {predicted_symbol(c): c for c in COINS}
    weights = {c: 0.0 for c in COINS}
    for pos in positions:
        coin = by_symbol.get(pos.get("symbol"))
        if coin is None or not equity:
            continue
        mv = pos.get("market_value")
        if mv is not None:
            weights[coin] = float(mv) / equity
        elif pos.get("weight") is not None:
            w = float(pos["weight"])
            qty = float(pos.get("qty") or 0)
            weights[coin] = -abs(w) if qty < 0 else abs(w)
    return weights


# ---------------------------------------------------------------- 状态

def load_state():
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- 主流程

def load_env_file():
    """Load KEY=VALUE lines from a .env beside this script (never committed)."""
    env_path = Path(__file__).resolve().parent / ".env"
    try:
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass


def run_once(execute):
    load_env_file()
    api_key = (os.environ.get("PREDICTED_API_KEY", "").strip()
               or os.environ.get("CT_API_KEY", "").strip())
    prefix = os.environ.get("ORDER_TAG_PREFIX", "mf1")
    if execute and not api_key:
        log("错误：--execute 需要先设置环境变量 PREDICTED_API_KEY")
        return 2

    log(f"模式：{'EXECUTE（真发模拟盘订单）' if execute else 'DRY-RUN（只打印，不发单）'}")

    signals, prices, closes_by_coin = {}, {}, {}
    for coin in COINS:
        closes = fetch_closes(coin)
        closes_by_coin[coin] = closes
        sig = signal_for_closes(closes)
        signals[coin] = sig
        prices[coin] = sig["close"]
        direction = {1: "多", -1: "空", 0: "平"}[sig["direction"]]
        log(f"{coin:5s} 现价 {sig['close']:.4g}  信号 {direction}（{sig['source']}）"
            f"  EMA20/50/200={sig['ema_fast']:.4g}/{sig['ema_slow']:.4g}/"
            f"{sig['ema_long']:.4g}  RSI2={sig['rsi2']:.0f}")

    scale, vol = vol_scale(closes_by_coin["BTC"])
    log(f"BTC 小时波动率 {vol * 100:.2f}%（目标 {VOL_TARGET * 100:.2f}%），"
        f"仓位缩放 x{scale:.2f}")

    weights = compute_target_weights(signals, scale)
    state = load_state()
    weights, notes = apply_stop_losses(weights, prices, state, time.time())
    for note in notes:
        log(note)

    gross = sum(abs(w) for w in weights.values())
    log("目标权重：" + "，".join(
        f"{c} {weights[c] * 100:+.1f}%" for c in COINS if weights[c] != 0)
        + f"；总名义仓位 {gross * 100:.1f}% 权益")

    client = PredictedClient(api_key) if api_key else None
    if client:
        acct = client.account()
        equity = float(acct.get("equity") or ASSUMED_EQUITY)
        positions = client.positions()
        current = current_weights_from_positions(positions, equity)
        log(f"账户权益 {equity:.2f}，当前持仓权重：" + "，".join(
            f"{c} {current[c] * 100:+.1f}%" for c in COINS if current[c] != 0)
            or "账户权益未知")
    else:
        equity = ASSUMED_EQUITY
        current = {c: 0.0 for c in COINS}
        log(f"未设置 PREDICTED_API_KEY，按假设权益 {equity:.0f}、空仓计算拟下单")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H")
    orders = plan_orders(weights, current, equity, prefix, stamp)
    if not orders:
        log("无需调仓（差额均小于阈值）")
    for order in orders:
        log(f"拟下单 {order['side']:4s} {order['symbol']:22s} "
            f"名义 ${order['notional']}  id={order['client_order_id']}"
            + (f"  {order['position_effect']}" if "position_effect" in order else ""))

    if execute:
        for order in orders:
            try:
                resp = client.place_order(order)
                log(f"已发单 {order['client_order_id']}，响应："
                    f"{json.dumps(resp, ensure_ascii=False)[:300]}")
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")[:300]
                log(f"发单失败 {order['client_order_id']}：HTTP {e.code} {body}")
            except Exception as e:  # 单笔失败不中断其余订单
                log(f"发单失败 {order['client_order_id']}：{e}")
        update_entry_state(weights, prices, state)
        save_state(state)
        log(f"状态已保存到 {STATE_PATH.name}")
    else:
        log("dry-run 结束，未发送任何订单，未写入状态文件")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="make.fun 量化比赛策略机器人（模拟盘）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="只打印拟下单（默认）")
    mode.add_argument("--execute", action="store_true",
                      help="真正向 predicted.gg 模拟盘发单（需 PREDICTED_API_KEY）")
    run = parser.add_mutually_exclusive_group()
    run.add_argument("--once", action="store_true", help="运行一次（默认）")
    run.add_argument("--loop", action="store_true",
                     help="循环模式：每小时整点后 2 分钟运行一次")
    args = parser.parse_args(argv)

    if not args.loop:
        return run_once(execute=args.execute)
    log("循环模式启动，Ctrl+C 退出")
    while True:
        try:
            run_once(execute=args.execute)
        except Exception as e:
            log(f"本轮出错：{e}，下一小时重试")
        now = datetime.now()
        sleep_s = 3600 - (now.minute * 60 + now.second) + 120
        log(f"休眠 {sleep_s // 60} 分钟到下一轮")
        time.sleep(sleep_s)


if __name__ == "__main__":
    sys.exit(main())
