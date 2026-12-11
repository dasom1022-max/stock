"""자동매매 엔진: 신호 탐지 → 리스크 점검 → 텔레그램 승인 → 주문 → 기록.

broker 는 KISClient 와 같은 메서드(get_price, get_daily_closes, get_balance, order)를,
notifier 는 Telegram 과 같은 메서드(send, edit, answer_callback, poll)를 가지면 됩니다(테스트용 가짜 객체 가능).
"""

from __future__ import annotations

import csv
import json
import secrets
import time
import traceback
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .strategy import Signal, evaluate

KST = ZoneInfo("Asia/Seoul")

HELP = (
    "명령어\n"
    "/status  상태·잔고·대기 신호\n"
    "/stop    즉시 정지 (신호·주문 모두 중단)\n"
    "/start   재개\n"
    "/pending 승인 대기 목록\n"
    "/help    도움말"
)


def now_kst() -> datetime:
    return datetime.now(KST)


class Engine:
    def __init__(self, broker, notifier, cfg: dict, state_dir: Path, mode_label: str = "모의투자", clock=now_kst):
        self.broker = broker
        self.tg = notifier
        self.cfg = cfg
        self.risk = cfg["risk"]
        self.params = cfg["strategy"]
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = state_dir / "engine_state.json"
        self.trades_path = state_dir / "trades.csv"
        self.mode_label = mode_label
        self.clock = clock
        self.pending: dict[str, dict] = {}
        self.closes_cache: dict[str, tuple[str, list[int]]] = {}
        self.last_error_at = 0.0
        self.state = {"stopped": False, "day": "", "orders_today": 0, "start_equity": 0, "cooldown": {}, "loss_halt": False}
        self._load_state()

    # ---------------------------------------------------------------- state
    def _load_state(self) -> None:
        if self.state_path.exists():
            try:
                self.state.update(json.loads(self.state_path.read_text(encoding="utf-8")))
            except ValueError:
                pass

    def _save_state(self) -> None:
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")

    def _roll_day(self, balance: dict | None) -> None:
        today = self.clock().strftime("%Y-%m-%d")
        if self.state["day"] != today:
            self.state.update({"day": today, "orders_today": 0, "start_equity": 0, "cooldown": {}, "loss_halt": False})
        if balance and not self.state["start_equity"] and balance.get("total_eval"):
            self.state["start_equity"] = balance["total_eval"]
        self._save_state()

    def _log_trade(self, row: dict) -> None:
        new = not self.trades_path.exists()
        with self.trades_path.open("a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(row.keys()))
            if new:
                w.writeheader()
            w.writerow(row)

    # ---------------------------------------------------------------- timing
    def _hm(self, s: str) -> tuple[int, int]:
        h, m = s.split(":")
        return int(h), int(m)

    def in_trading_hours(self) -> bool:
        t = self.clock()
        if t.weekday() >= 5:
            return False
        cur = (t.hour, t.minute)
        return self._hm(self.cfg["trading_hours"]["start"]) <= cur <= self._hm(self.cfg["trading_hours"]["end"])

    # ------------------------------------------------------------------ risk
    def check_risk(self, sig: Signal, balance: dict) -> str | None:
        """주문 불가 사유를 반환(가능하면 None)."""
        if self.state["stopped"]:
            return "정지 상태(/start 로 재개)"
        if not self.in_trading_hours():
            return "매매 시간 아님"
        if self.state["orders_today"] >= int(self.risk["max_orders_per_day"]):
            return f"일일 주문 한도({self.risk['max_orders_per_day']}건) 초과"
        if sig.side == "sell":
            held = balance["holdings"].get(sig.code, {}).get("qty", 0)
            return None if held > 0 else "보유 수량 없음"
        # 매수 전용 점검
        start = self.state.get("start_equity") or 0
        if start and balance.get("total_eval") and start - balance["total_eval"] >= float(self.risk["daily_loss_limit"]):
            self.state["loss_halt"] = True
            self._save_state()
        if self.state.get("loss_halt"):
            return f"일일 손실 한도({self.risk['daily_loss_limit']:,}원) 도달 — 오늘 신규 매수 중단"
        if sig.code not in balance["holdings"] and len(balance["holdings"]) >= int(self.risk["max_positions"]):
            return f"최대 보유 종목 수({self.risk['max_positions']}) 도달"
        amount = sig.qty * sig.price
        if amount > float(self.risk["max_amount_per_order"]):
            return f"1회 주문 한도 초과 ({amount:,}원 > {self.risk['max_amount_per_order']:,}원)"
        if amount > balance.get("cash", 0):
            return f"예수금 부족 ({balance.get('cash', 0):,}원)"
        return None

    def _auto_approved(self, sig: Signal) -> bool:
        mode = self.cfg["approval_mode"]
        return mode == "auto" or (mode == "auto_sell_only" and sig.side == "sell")

    # ------------------------------------------------------------------ scan
    def _past_closes(self, code: str) -> list[int]:
        today = self.clock().strftime("%Y%m%d")
        cached = self.closes_cache.get(code)
        if cached and cached[0] == today:
            return cached[1]
        rows = self.broker.get_daily_closes(code)
        closes = [c for d, c in rows if d < today]
        self.closes_cache[code] = (today, closes)
        return closes

    def tick(self) -> list[Signal]:
        """한 번 훑어보며 신호를 만들고, 승인 요청(또는 자동 실행)합니다."""
        if self.state["stopped"] or not self.in_trading_hours():
            return []
        balance = self.broker.get_balance()
        self._roll_day(balance)
        pending_codes = {p["signal"].code for p in self.pending.values()}
        now = time.time()
        cooldown_sec = float(self.risk["signal_cooldown_min"]) * 60
        made = []
        for target in self.cfg["targets"]:
            code = target["code"]
            if code in pending_codes or now - self.state["cooldown"].get(code, 0) < cooldown_sec:
                continue
            price = self.broker.get_price(code)["price"]
            sig = evaluate(target, price, self._past_closes(code), balance["holdings"].get(code), self.params)
            if sig is None:
                continue
            reason = self.check_risk(sig, balance)
            self.state["cooldown"][code] = now
            self._save_state()
            if reason:
                print(f"[engine] {sig.name} {sig.side} 신호 보류: {reason}")
                continue
            made.append(sig)
            if self._auto_approved(sig):
                self.tg.send(f"🤖 자동 실행: {self._describe(sig)}")
                self.execute(sig)
            else:
                self.request_approval(sig)
        return made

    # -------------------------------------------------------------- approval
    def _describe(self, sig: Signal) -> str:
        side = "🔴 매수" if sig.side == "buy" else "🔵 매도"
        return (
            f"[{self.mode_label}] {side} {sig.name}({sig.code})\n"
            f"{sig.qty:,}주 × 약 {sig.price:,}원 = 약 {sig.qty * sig.price:,}원\n"
            f"사유: {sig.reason}"
        )

    def request_approval(self, sig: Signal) -> str:
        pid = secrets.token_hex(4)
        timeout = int(self.cfg["approval_timeout_sec"])
        text = self._describe(sig) + f"\n⏱ {timeout // 60}분 {timeout % 60}초 안에 승인하지 않으면 자동 취소"
        msgs = self.tg.send(text, buttons=[[("✅ 승인", f"ap:{pid}"), ("❌ 거절", f"rj:{pid}")]])
        self.pending[pid] = {"signal": sig, "created": time.time(), "msgs": msgs, "text": self._describe(sig)}
        return pid

    def _close_pending(self, pid: str, suffix: str) -> None:
        p = self.pending.pop(pid, None)
        if p:
            for chat_id, mid in p["msgs"]:
                self.tg.edit(chat_id, mid, p["text"] + "\n\n" + suffix)

    def expire_pending(self) -> None:
        timeout = int(self.cfg["approval_timeout_sec"])
        for pid, p in list(self.pending.items()):
            if time.time() - p["created"] > timeout:
                self._close_pending(pid, "⌛ 시간 초과로 취소됨")

    def handle_callback(self, ev: dict) -> None:
        data = ev.get("data", "")
        action, _, pid = data.partition(":")
        if pid not in self.pending:
            self.tg.answer_callback(ev["callback_id"], "이미 처리됐거나 만료된 신호입니다")
            return
        if action == "rj":
            self.tg.answer_callback(ev["callback_id"], "거절했습니다")
            self._close_pending(pid, "❌ 거절됨")
            return
        if action != "ap":
            return
        p = self.pending[pid]
        if time.time() - p["created"] > int(self.cfg["approval_timeout_sec"]):
            self.tg.answer_callback(ev["callback_id"], "만료된 신호입니다")
            self._close_pending(pid, "⌛ 시간 초과로 취소됨")
            return
        self.tg.answer_callback(ev["callback_id"], "주문 처리 중…")
        result = self.execute(p["signal"])
        self._close_pending(pid, result)

    # --------------------------------------------------------------- execute
    def execute(self, sig: Signal) -> str:
        """승인 직후 가격·잔고를 다시 확인한 뒤 주문합니다. 결과 문구를 반환하고 텔레그램에도 알립니다."""
        try:
            balance = self.broker.get_balance()
            self._roll_day(balance)
            fresh = self.broker.get_price(sig.code)["price"]
            slip = abs(fresh / sig.price - 1) * 100 if sig.price else 0
            if slip > float(self.cfg["max_slippage_pct"]):
                msg = f"⚠️ 미실행: 신호 이후 가격 변동 {slip:.2f}% > 허용 {self.cfg['max_slippage_pct']}% (현재 {fresh:,}원)"
                self.tg.send(msg)
                return msg
            qty = sig.qty
            if sig.side == "sell":
                qty = min(qty, balance["holdings"].get(sig.code, {}).get("qty", 0))
            elif fresh > 0:  # 승인 사이 가격이 올랐으면 1회 한도 안으로 수량을 줄임
                qty = min(qty, int(float(self.risk["max_amount_per_order"]) // fresh))
            checked = Signal(sig.side, sig.code, sig.name, qty, fresh, sig.reason)
            reason = self.check_risk(checked, balance) if qty > 0 else "보유 수량 없음"
            if reason:
                msg = f"⚠️ 미실행: {reason}"
                self.tg.send(msg)
                return msg
            limit_price = None if self.cfg["order_type"] == "market" else fresh
            if self.cfg.get("dry_run"):
                odno = "관찰모드-실주문없음"
            else:
                odno = self.broker.order(sig.side, sig.code, qty, limit_price)
        except Exception as exc:  # noqa: BLE001
            msg = f"❗ 주문 실패: {exc}"
            self.tg.send(msg)
            return msg

        if not self.cfg.get("dry_run"):
            self.state["orders_today"] += 1
        self.state["cooldown"][sig.code] = time.time()
        self._save_state()
        self._log_trade({
            "time": self.clock().strftime("%Y-%m-%d %H:%M:%S"), "mode": self.mode_label, "side": sig.side,
            "code": sig.code, "name": sig.name, "qty": qty, "price_at_order": fresh,
            "order_type": self.cfg["order_type"], "order_no": odno, "reason": sig.reason,
            "dry_run": bool(self.cfg.get("dry_run")),
        })
        side = "매수" if sig.side == "buy" else "매도"
        if self.cfg.get("dry_run"):
            msg = f"🧪 [관찰 모드] {side} 주문을 보냈을 상황입니다(실제 주문 없음): {sig.name} {qty:,}주 × {fresh:,}원"
            self.tg.send(msg)
            return msg
        msg = f"✅ {side} 주문 접수: {sig.name} {qty:,}주 (주문가 기준 {fresh:,}원) · 주문번호 {odno}\n※ 체결 여부는 /status 로 확인"
        self.tg.send(msg)
        return msg

    # -------------------------------------------------------------- commands
    def status_text(self) -> str:
        lines = [f"[{self.mode_label}]{' 🧪관찰모드' if self.cfg.get('dry_run') else ''} {'⛔ 정지' if self.state['stopped'] else '▶️ 실행 중'}"
                 + (" · 장외시간" if not self.in_trading_hours() else "")]
        try:
            b = self.broker.get_balance()
            lines.append(f"평가금액 {b['total_eval']:,}원 · 예수금 {b['cash']:,}원")
            start = self.state.get("start_equity")
            if start and b["total_eval"]:
                lines.append(f"오늘 손익(평가 기준) {b['total_eval'] - start:+,}원")
            for code, h in b["holdings"].items():
                lines.append(f"· {h['name']}({code}) {h['qty']:,}주 평단 {h['avg_price']:,.0f} 현재 {h['price']:,} ({h['pnl_rate']:+.2f}%)")
            if not b["holdings"]:
                lines.append("보유 종목 없음")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"잔고 조회 실패: {exc}")
        lines.append(f"오늘 주문 {self.state['orders_today']}/{self.risk['max_orders_per_day']}건 · 승인 대기 {len(self.pending)}건")
        if self.state.get("loss_halt"):
            lines.append("⚠️ 일일 손실 한도 도달 — 신규 매수 중단 중")
        return "\n".join(lines)

    def handle_command(self, ev: dict) -> None:
        cmd = ev["text"].split()[0].split("@")[0].lower()
        if cmd == "/stop":
            self.state["stopped"] = True
            self._save_state()
            for pid in list(self.pending):
                self._close_pending(pid, "⛔ 정지 명령으로 취소됨")
            self.tg.send("⛔ 자동매매를 정지했습니다. 대기 중 신호도 모두 취소했습니다. 재개: /start")
        elif cmd == "/start":
            self.state["stopped"] = False
            self._save_state()
            self.tg.send("▶️ 자동매매를 재개했습니다.")
        elif cmd == "/status":
            self.tg.send(self.status_text())
        elif cmd == "/pending":
            if not self.pending:
                self.tg.send("승인 대기 신호 없음")
            for pid, p in self.pending.items():
                left = int(self.cfg["approval_timeout_sec"] - (time.time() - p["created"]))
                self.tg.send(p["text"] + f"\n(남은 시간 {max(left, 0)}초)")
        else:
            self.tg.send(HELP)

    def handle_event(self, ev: dict) -> None:
        if ev["type"] == "callback":
            self.handle_callback(ev)
        elif ev["type"] == "command":
            self.handle_command(ev)

    # ------------------------------------------------------------------ loop
    def _report_error(self, where: str, exc: Exception) -> None:
        traceback.print_exc()
        if time.time() - self.last_error_at > 600:  # 10분에 한 번만 알림
            self.last_error_at = time.time()
            self.tg.send(f"❗ 오류({where}): {exc}")

    def run_forever(self) -> None:
        self.tg.skip_old_updates()
        targets = ", ".join(t["name"] for t in self.cfg["targets"])
        self.tg.send(
            f"🤖 자동매매 시작 [{self.mode_label}]"
            + (" 🧪 관찰 모드(실제 주문 없음)" if self.cfg.get("dry_run") else " 💰 실제 주문 모드")
            + f"\n대상: {targets}\n승인 방식: {self.cfg['approval_mode']}\n" + HELP
        )
        last_tick = 0.0
        while True:
            try:
                for ev in self.tg.poll(timeout=5):
                    self.handle_event(ev)
            except Exception as exc:  # noqa: BLE001
                self._report_error("텔레그램", exc)
                time.sleep(5)
            self.expire_pending()
            if time.time() - last_tick >= int(self.cfg["check_interval_sec"]):
                last_tick = time.time()
                try:
                    self.tick()
                except Exception as exc:  # noqa: BLE001
                    self._report_error("시세 점검", exc)
