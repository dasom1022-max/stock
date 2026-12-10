"""python -m trader [--check]"""

from __future__ import annotations

import argparse
import sys

from .config import STATE_DIR, ConfigError, load_settings, load_trade_config
from .engine import Engine
from .kis import KISClient
from .telegram import Telegram


def check(settings, cfg) -> int:
    print(f"모드: {settings.mode_label}  계좌: {settings.cano[:4]}****-{settings.product_code}")
    print("대상:", ", ".join(f"{t['name']}({t['code']})" for t in cfg["targets"]))
    ok = True
    kis = KISClient(settings, STATE_DIR)
    try:
        kis.token()
        print("✔ KIS 토큰 발급/재사용 OK")
        b = kis.get_balance()
        print(f"✔ 잔고 조회 OK — 평가금액 {b['total_eval']:,}원, 예수금 {b['cash']:,}원, 보유 {len(b['holdings'])}종목")
        t = cfg["targets"][0]
        p = kis.get_price(t["code"])
        closes = kis.get_daily_closes(t["code"])
        print(f"✔ 시세 조회 OK — {t['name']} 현재가 {p['price']:,}원 ({p['change_rate']:+.2f}%), 일별 종가 {len(closes)}일치")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"✘ KIS 점검 실패: {exc}")
    try:
        tg = Telegram(settings.tg_token, settings.allowed_ids)
        sent = tg.send(f"🔧 자동매매 연결 점검 메시지 [{settings.mode_label}] — 받으셨다면 텔레그램 연결 OK")
        print("✔ 텔레그램 발송 OK" if sent else "✘ 텔레그램 발송 실패 (chat id 확인)")
        ok = ok and bool(sent)
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"✘ 텔레그램 점검 실패: {exc}")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="관심종목 자동매매 (KIS + 텔레그램 승인)")
    ap.add_argument("--check", action="store_true", help="연결 점검만 하고 종료")
    args = ap.parse_args()
    try:
        settings = load_settings()
        cfg = load_trade_config()
    except ConfigError as exc:
        print(f"설정 오류: {exc}")
        return 2
    if args.check:
        return check(settings, cfg)

    engine = Engine(
        KISClient(settings, STATE_DIR),
        Telegram(settings.tg_token, settings.allowed_ids),
        cfg,
        STATE_DIR,
        mode_label=settings.mode_label,
    )
    try:
        engine.run_forever()
    except KeyboardInterrupt:
        engine.tg.send("⏹ 자동매매 프로그램이 종료되었습니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
