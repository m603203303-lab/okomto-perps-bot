"""合成 K 线验证信号逻辑与下单差额计算。运行：python3 -m unittest discover -s tests -v"""

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main


def trending_closes(n=300, start=100.0, drift=0.001, noise=0.001):
    closes, price = [], start
    for i in range(n):
        price *= (1 + drift + noise * math.sin(i / 3.0))
        closes.append(price)
    return closes


def sig(direction, source="趋势"):
    return {"direction": direction, "source": source}


class TestIndicators(unittest.TestCase):
    def test_ema_of_constant_series(self):
        out = main.ema_series([10.0] * 60, 20)
        self.assertAlmostEqual(out[-1], 10.0)

    def test_rsi_extremes(self):
        up = [float(i) for i in range(1, 60)]
        down = [float(60 - i) for i in range(59)]
        self.assertEqual(main.rsi_series(up, 2)[-1], 100.0)
        self.assertEqual(main.rsi_series(down, 2)[-1], 0.0)

    def test_uptrend_is_long_trend(self):
        s = main.signal_for_closes(trending_closes(drift=0.002))
        self.assertEqual(s["direction"], 1)
        self.assertEqual(s["source"], "趋势")

    def test_downtrend_is_short_trend(self):
        s = main.signal_for_closes(trending_closes(drift=-0.002))
        self.assertEqual(s["direction"], -1)
        self.assertEqual(s["source"], "趋势")

    def test_flat_series_no_trend(self):
        closes = [100.0 + 0.05 * math.sin(i / 5.0) for i in range(300)]
        s = main.signal_for_closes(closes)
        self.assertIn(s["direction"], (-1, 0, 1))
        self.assertNotEqual(s["source"], "趋势")

    def test_vol_scale_only_shrinks(self):
        calm = trending_closes(drift=0.0, noise=0.0005)
        wild = [100.0 * (1 + 0.03 * math.sin(i)) for i in range(300)]
        scale_calm, _ = main.vol_scale(calm)
        scale_wild, vol_wild = main.vol_scale(wild)
        self.assertEqual(scale_calm, 1.0)
        self.assertLess(scale_wild, 1.0)
        self.assertGreaterEqual(scale_wild, main.VOL_SCALE_FLOOR)
        self.assertGreater(vol_wild, main.VOL_TARGET)


class TestWeights(unittest.TestCase):
    def test_direction_and_gross_caps(self):
        signals = {c: sig(1) for c in main.COINS}
        w = main.compute_target_weights(signals, 1.0)
        self.assertLessEqual(sum(w.values()), main.MAX_DIRECTION_WEIGHT + 1e-9)
        self.assertLessEqual(sum(abs(x) for x in w.values()),
                             main.MAX_GROSS_WEIGHT + 1e-9)
        for x in w.values():
            self.assertLessEqual(abs(x), main.MAX_SYMBOL_WEIGHT)

    def test_mixed_signals_respect_both_direction_caps(self):
        signals = {c: sig(1 if i % 2 == 0 else -1)
                   for i, c in enumerate(main.COINS)}
        w = main.compute_target_weights(signals, 1.0)
        self.assertLessEqual(sum(x for x in w.values() if x > 0),
                             main.MAX_DIRECTION_WEIGHT + 1e-9)
        self.assertGreaterEqual(sum(x for x in w.values() if x < 0),
                                -main.MAX_DIRECTION_WEIGHT - 1e-9)

    def test_sleeve_factors_and_scale(self):
        signals = {"BTC": sig(1, "趋势"), "ETH": sig(1, "Bollinger")}
        w = main.compute_target_weights(signals, 0.5)
        self.assertAlmostEqual(w["BTC"], main.BASE_WEIGHT * 0.5)
        self.assertAlmostEqual(w["ETH"], main.BASE_WEIGHT * 0.5 * 0.5)

    def test_no_bnb_sol(self):
        self.assertNotIn("BNB", main.COINS)
        self.assertNotIn("SOL", main.COINS)


class TestStopLoss(unittest.TestCase):
    def test_stop_triggers_and_cooldown_blocks_reentry(self):
        state = {"BTC": {"entry_price": 100.0, "direction": 1}}
        weights, notes = main.apply_stop_losses(
            {"BTC": 0.06}, {"BTC": 96.9}, state, now_ts=1000.0)
        self.assertEqual(weights["BTC"], 0.0)
        self.assertTrue(notes)
        # 冷却期内同方向不重开
        weights2, _ = main.apply_stop_losses(
            {"BTC": 0.06}, {"BTC": 97.0}, state, now_ts=2000.0)
        self.assertEqual(weights2["BTC"], 0.0)
        # 冷却结束后可重开
        later = 1000.0 + main.STOP_COOLDOWN_HOURS * 3600 + 1
        weights3, _ = main.apply_stop_losses(
            {"BTC": 0.06}, {"BTC": 97.0}, state, now_ts=later)
        self.assertEqual(weights3["BTC"], 0.06)

    def test_stop_not_triggered_inside_band(self):
        state = {"BTC": {"entry_price": 100.0, "direction": -1}}
        weights, notes = main.apply_stop_losses(
            {"BTC": -0.06}, {"BTC": 102.9}, state, now_ts=0.0)
        self.assertEqual(weights["BTC"], -0.06)
        self.assertEqual(notes, [])


class TestPlanOrders(unittest.TestCase):
    def test_below_threshold_no_order(self):
        orders = main.plan_orders({"BTC": 0.01}, {"BTC": 0.0},
                                  100_000, "mf1", "2026123108")
        self.assertEqual(orders, [])

    def test_open_long_order_fields(self):
        orders = main.plan_orders({"BTC": 0.06}, {"BTC": 0.0},
                                  100_000, "mf1", "2026123108")
        self.assertEqual(len(orders), 1)
        o = orders[0]
        self.assertEqual(o["symbol"], "BTC-PERP.HYPERLIQUID")
        self.assertEqual(o["asset_class"], "crypto")
        self.assertEqual(o["side"], "buy")
        self.assertEqual(o["type"], "market")
        self.assertEqual(o["notional"], "6000.00")
        self.assertEqual(o["position_effect"], "open")
        self.assertRegex(o["client_order_id"], main.CLIENT_ORDER_ID_RE)

    def test_close_and_flip_splitting(self):
        # 平仓：目标 0
        orders = main.plan_orders({"ETH": 0.0}, {"ETH": 0.06},
                                  100_000, "mf1", "2026123108")
        self.assertEqual(orders[0]["side"], "sell")
        self.assertEqual(orders[0]["position_effect"], "close")
        # 翻仓差额 30% > 单笔上限 20%，应拆两笔
        orders = main.plan_orders({"ETH": -0.15}, {"ETH": 0.15},
                                  100_000, "mf1.abc12345", "2026123108")
        self.assertEqual(len(orders), 2)
        total = sum(float(o["notional"]) for o in orders)
        self.assertAlmostEqual(total, 30_000.0)
        for o in orders:
            self.assertLessEqual(float(o["notional"]),
                                 main.MAX_ORDER_WEIGHT * 100_000)
            self.assertRegex(o["client_order_id"], main.CLIENT_ORDER_ID_RE)

    def test_prefix_sanitized_and_idempotent_ids(self):
        a = main.plan_orders({"BTC": 0.06}, {}, 100_000, "mf1!!", "2026123108")
        b = main.plan_orders({"BTC": 0.06}, {}, 100_000, "mf1!!", "2026123108")
        self.assertEqual(a[0]["client_order_id"], b[0]["client_order_id"])
        self.assertRegex(a[0]["client_order_id"], main.CLIENT_ORDER_ID_RE)


class TestPositionsParsing(unittest.TestCase):
    def test_current_weights(self):
        positions = [
            {"symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.1",
             "market_value": "5000"},
            {"symbol": "ETH-PERP.HYPERLIQUID", "qty": "-2",
             "market_value": "-3000"},
            {"symbol": "SOL-PERP.HYPERLIQUID", "qty": "1",
             "market_value": "9999"},  # 非策略标的应忽略
        ]
        w = main.current_weights_from_positions(positions, 100_000)
        self.assertAlmostEqual(w["BTC"], 0.05)
        self.assertAlmostEqual(w["ETH"], -0.03)
        self.assertEqual(w["DOGE"], 0.0)


if __name__ == "__main__":
    unittest.main()
