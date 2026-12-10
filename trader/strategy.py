"""매매 신호 규칙.

⚠ 아래 규칙은 시스템 동작을 모의투자로 검증하기 위한 '예시'입니다. 수익을 보장하지 않으며,
  실제 운용 규칙은 사용자가 정해 이 파일(또는 trade_config.json 의 strategy 값)을 바꿔야 합니다.

예시 규칙 (ma_breakout_example)
- 매수: 미보유 종목이 전일까지 N일 이동평균 아래였다가, 오늘 현재가가 N일선 위로 올라서면
- 매도: 보유 종목의 수익률이 손절선 이하 / 익절선 이상이면 전량
        (옵션) 현재가가 N일선 아래로 내려가면 전량
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Signal:
    side: str  # buy | sell
    code: str
    name: str
    qty: int
    price: int  # 신호 시점 현재가
    reason: str


def moving_average(values: list[float], n: int) -> float | None:
    if n <= 0 or len(values) < n:
        return None
    return sum(values[-n:]) / n


def evaluate(target: dict, price: int, past_closes: list[int], holding: dict | None, params: dict) -> Signal | None:
    """target={code,name}, price=현재가, past_closes=오늘 제외 과거 종가(오래된 순), holding=보유정보 or None."""
    if price <= 0:
        return None
    n = int(params.get("ma_days", 20))
    code, name = target["code"], target["name"]

    if holding and holding.get("qty", 0) > 0:
        avg = float(holding.get("avg_price") or 0)
        if avg > 0:
            pnl = (price / avg - 1) * 100
            stop, take = float(params.get("stop_loss_pct", 3)), float(params.get("take_profit_pct", 5))
            if pnl <= -stop:
                return Signal("sell", code, name, holding["qty"], price, f"손절선 도달 ({pnl:+.2f}% ≤ -{stop}%)")
            if pnl >= take:
                return Signal("sell", code, name, holding["qty"], price, f"익절선 도달 ({pnl:+.2f}% ≥ +{take}%)")
        if params.get("sell_below_ma"):
            ma_now = moving_average(past_closes[-(n - 1):] + [price], n) if n > 1 else price
            if ma_now and price < ma_now:
                return Signal("sell", code, name, holding["qty"], price, f"{n}일선 이탈 ({price:,} < {ma_now:,.0f})")
        return None

    # 미보유 → 매수 조건
    if len(past_closes) < n + 1:
        return None
    ma_prev = moving_average(past_closes, n)
    ma_now = moving_average(past_closes[-(n - 1):] + [price], n) if n > 1 else price
    prev_close = past_closes[-1]
    if ma_prev is None or ma_now is None:
        return None
    if prev_close < ma_prev and price > ma_now:
        qty = math.floor(float(params.get("buy_amount", 0)) / price)
        if qty >= 1:
            return Signal(
                "buy", code, name, qty, price,
                f"{n}일선 상향 돌파 (전일 {prev_close:,} < {ma_prev:,.0f} → 현재 {price:,} > {ma_now:,.0f})",
            )
    return None
