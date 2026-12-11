"""오프라인 테스트: 가짜 증권사·가짜 텔레그램으로 신호→승인→주문→리스크 흐름을 검증합니다.

실행: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from trader.config import DEFAULT_TRADE_CONFIG, ConfigError, resolve_targets
from trader.engine import KST, Engine
from trader.strategy import evaluate


class FakeBroker:
    def __init__(self):
        self.prices = {}
        self.closes = {}
        self.holdings = {}
        self.cash = 10_000_000
        self.total_eval = 10_000_000
        self.orders = []

    def get_price(self, code):
        return {"price": self.prices[code], "change_rate": 0.0, "volume": 0}

    def get_daily_closes(self, code):
        return self.closes[code]

    def get_balance(self):
        return {"cash": self.cash, "total_eval": self.total_eval, "holdings": copy.deepcopy(self.holdings)}

    def order(self, side, code, qty, price=None):
        self.orders.append((side, code, qty, price))
        return f"000{len(self.orders)}"


class FakeTG:
    def __init__(self):
        self.sent, self.edits, self.answers = [], [], []

    def send(self, text, buttons=None):
        self.sent.append((text, buttons))
        return [(111, len(self.sent))]

    def edit(self, chat_id, mid, text):
        self.edits.append(text)

    def answer_callback(self, cid, text=""):
        self.answers.append(text)

    def poll(self, timeout=5):
        return []

    def skip_old_updates(self):
        pass


def weekday_clock(h=10, m=0):
    return lambda: datetime(2026, 12, 10, h, m, tzinfo=KST)  # 목요일


def make_closes(values, start_day=1):
    return [(f"202611{start_day + i:02d}", v) for i, v in enumerate(values)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = copy.deepcopy(DEFAULT_TRADE_CONFIG)
        self.cfg["targets"] = [{"code": "005930", "name": "삼성전자"}]
        self.cfg["dry_run"] = False
        self.broker, self.tg = FakeBroker(), FakeTG()
        # 21일 동안 100 → 마지막날 90 (20일선 아래), 오늘 현재가 110 → 상향 돌파
        self.broker.closes["005930"] = make_closes([100] * 20 + [90])
        self.broker.prices["005930"] = 110

    def tearDown(self):
        self.tmp.cleanup()

    def engine(self, clock=None):
        return Engine(self.broker, self.tg, self.cfg, Path(self.tmp.name), clock=clock or weekday_clock())

    def approve_last(self, eng, action="ap"):
        pid = next(iter(eng.pending))
        eng.handle_callback({"data": f"{action}:{pid}", "callback_id": "x", "chat_id": 111, "message_id": 1})


class StrategyTests(unittest.TestCase):
    params = DEFAULT_TRADE_CONFIG["strategy"]
    t = {"code": "005930", "name": "삼성전자"}

    def test_breakout_buy(self):
        s = evaluate(self.t, 110, [100] * 20 + [90], None, self.params)
        self.assertEqual((s.side, s.qty), ("buy", 1_000_000 // 110))

    def test_no_buy_without_cross(self):
        self.assertIsNone(evaluate(self.t, 110, [100] * 20 + [105], None, self.params))

    def test_stop_loss_and_take_profit(self):
        h = {"qty": 10, "avg_price": 100}
        self.assertIn("손절", evaluate(self.t, 96, [100] * 21, h, self.params).reason)
        self.assertIn("익절", evaluate(self.t, 106, [100] * 21, h, self.params).reason)
        self.assertIsNone(evaluate(self.t, 101, [100] * 21, h, self.params))

    def test_targets_must_be_in_watchlist(self):
        wl = {"domestic": [{"name": "삼성전자", "code": "005930"}]}
        self.assertEqual(resolve_targets(["삼성 전자"], wl)[0]["code"], "005930")
        with self.assertRaises(ConfigError):
            resolve_targets(["테슬라"], wl)


class EngineTests(Base):
    def test_signal_needs_approval_then_orders(self):
        eng = self.engine()
        eng.tick()
        self.assertEqual(len(eng.pending), 1)
        self.assertEqual(self.broker.orders, [])  # 승인 전에는 주문 없음
        self.assertIn("ap:", self.tg.sent[-1][1][0][0][1])
        self.approve_last(eng)
        self.assertEqual(self.broker.orders, [("buy", "005930", 9090, None)])
        self.assertEqual(eng.pending, {})
        self.assertTrue((Path(self.tmp.name) / "trades.csv").exists())

    def test_small_price_rise_trims_qty_to_limit(self):
        eng = self.engine()
        eng.tick()
        self.broker.prices["005930"] = 111  # +0.9% (허용 범위)
        self.approve_last(eng)
        side, code, qty, _ = self.broker.orders[0]
        self.assertLessEqual(qty * 111, 1_000_000)

    def test_dry_run_never_orders(self):
        self.cfg["dry_run"] = True
        eng = self.engine()
        eng.tick()
        self.approve_last(eng)
        self.assertEqual(self.broker.orders, [])
        self.assertIn("관찰 모드", self.tg.sent[-1][0])
        self.assertEqual(eng.state["orders_today"], 0)

    def test_dry_run_is_default(self):
        self.assertTrue(DEFAULT_TRADE_CONFIG["dry_run"])

    def test_reject(self):
        eng = self.engine()
        eng.tick()
        self.approve_last(eng, "rj")
        self.assertEqual(self.broker.orders, [])
        self.assertIn("거절", self.tg.edits[-1])

    def test_expired_approval_does_nothing(self):
        eng = self.engine()
        eng.tick()
        pid = next(iter(eng.pending))
        eng.pending[pid]["created"] -= 1000
        eng.handle_callback({"data": f"ap:{pid}", "callback_id": "x"})
        self.assertEqual(self.broker.orders, [])

    def test_double_click_orders_once(self):
        eng = self.engine()
        eng.tick()
        pid = next(iter(eng.pending))
        for _ in range(2):
            eng.handle_callback({"data": f"ap:{pid}", "callback_id": "x"})
        self.assertEqual(len(self.broker.orders), 1)

    def test_slippage_blocks(self):
        eng = self.engine()
        eng.tick()
        self.broker.prices["005930"] = 115  # +4.5%
        self.approve_last(eng)
        self.assertEqual(self.broker.orders, [])
        self.assertIn("가격 변동", self.tg.sent[-1][0])

    def test_outside_hours_no_signal(self):
        eng = self.engine(clock=weekday_clock(16, 0))
        self.assertEqual(eng.tick(), [])
        eng2 = self.engine(clock=lambda: datetime(2026, 12, 12, 10, 0, tzinfo=KST))  # 토요일
        self.assertEqual(eng2.tick(), [])

    def test_stop_command(self):
        eng = self.engine()
        eng.tick()
        eng.handle_command({"text": "/stop", "chat_id": 111})
        self.assertEqual(eng.pending, {})
        self.assertEqual(eng.tick(), [])
        eng.handle_command({"text": "/start", "chat_id": 111})
        self.assertFalse(eng.state["stopped"])

    def test_order_amount_limit(self):
        self.cfg["risk"]["max_amount_per_order"] = 500_000
        eng = self.engine()
        eng.tick()
        self.assertEqual(eng.pending, {})

    def test_daily_loss_halts_buys_but_not_sells(self):
        eng = self.engine()
        self.broker.total_eval = 10_000_000
        eng._roll_day(self.broker.get_balance())
        self.broker.total_eval = 9_600_000  # -40만 > 한도 30만
        eng.tick()
        self.assertEqual(eng.pending, {})
        # 보유 종목 손절 매도는 허용
        self.broker.holdings = {"005930": {"name": "삼성전자", "qty": 5, "avg_price": 120, "price": 110, "pnl_rate": -8}}
        eng.state["cooldown"] = {}
        eng.tick()
        self.approve_last(eng)
        self.assertEqual(self.broker.orders, [("sell", "005930", 5, None)])

    def test_auto_sell_only(self):
        self.cfg["approval_mode"] = "auto_sell_only"
        self.broker.holdings = {"005930": {"name": "삼성전자", "qty": 5, "avg_price": 120, "price": 110, "pnl_rate": -8}}
        eng = self.engine()
        eng.tick()
        self.assertEqual(self.broker.orders, [("sell", "005930", 5, None)])

    def test_cooldown_prevents_spam(self):
        self.cfg["risk"]["max_amount_per_order"] = 500_000  # 신호는 나오지만 한도에 막힘
        eng = self.engine()
        eng.tick()
        eng.tick()
        self.assertEqual([s for s in self.tg.sent if s[1]], [])


if __name__ == "__main__":
    unittest.main()
