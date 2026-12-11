"""설정 로딩: 비밀값은 .env(저장소에 올리지 않음), 매매 규칙은 trade_config.json."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "trader_state"
ENV_PATH = ROOT / ".env"
TRADE_CONFIG_PATH = ROOT / "trade_config.json"
WATCHLIST_PATH = ROOT / "watchlist.json"

LIVE_CONFIRM_VALUE = "YES_REAL_MONEY"


class ConfigError(RuntimeError):
    pass


def load_dotenv(path: Path = ENV_PATH) -> None:
    """간단한 .env 로더 (KEY=VALUE). 이미 설정된 환경변수는 덮어쓰지 않습니다."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def _parse_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part:
            try:
                ids.add(int(part))
            except ValueError as exc:
                raise ConfigError(f"텔레그램 chat id 형식 오류: {part}") from exc
    return ids


@dataclass
class Settings:
    mode: str  # "paper" | "live"
    app_key: str
    app_secret: str
    cano: str  # 계좌번호 앞 8자리
    product_code: str  # 계좌상품코드 2자리 (보통 01)
    tg_token: str
    allowed_ids: set[int] = field(default_factory=set)

    @property
    def is_paper(self) -> bool:
        return self.mode == "paper"

    @property
    def mode_label(self) -> str:
        return "모의투자" if self.is_paper else "⚠️실전투자"


def load_settings() -> Settings:
    load_dotenv()
    env = os.environ
    mode = env.get("KIS_MODE", "paper").strip().lower()
    if mode not in ("paper", "live"):
        raise ConfigError("KIS_MODE 는 paper 또는 live 여야 합니다.")
    if mode == "live" and env.get("KIS_LIVE_CONFIRM", "") != LIVE_CONFIRM_VALUE:
        raise ConfigError(
            f"실전 모드는 KIS_LIVE_CONFIRM={LIVE_CONFIRM_VALUE} 를 .env 에 직접 적어야 켜집니다."
        )

    prefix = "KIS_PAPER_" if mode == "paper" else "KIS_LIVE_"
    app_key = env.get(prefix + "APP_KEY", "").strip()
    app_secret = env.get(prefix + "APP_SECRET", "").strip()
    account = env.get(prefix + "ACCOUNT_NO", "").strip()
    product = env.get(prefix + "ACCOUNT_PRODUCT", "01").strip() or "01"
    if "-" in account:  # 12345678-01 형식 허용
        account, product = account.split("-", 1)
    missing = [n for n, v in [("APP_KEY", app_key), ("APP_SECRET", app_secret), ("ACCOUNT_NO", account)] if not v]
    if missing:
        raise ConfigError(".env 에 " + ", ".join(prefix + m for m in missing) + " 가 없습니다.")
    if not (account.isdigit() and len(account) == 8):
        raise ConfigError(f"{prefix}ACCOUNT_NO 는 계좌번호 앞 8자리 숫자여야 합니다.")

    tg_token = (env.get("TRADE_TELEGRAM_BOT_TOKEN") or env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    id_raw = env.get("TRADE_ALLOWED_CHAT_IDS") or env.get("TELEGRAM_CHAT_IDS") or env.get("TELEGRAM_CHAT_ID") or ""
    allowed = _parse_ids(id_raw)
    if not tg_token:
        raise ConfigError(".env 에 TRADE_TELEGRAM_BOT_TOKEN(또는 TELEGRAM_BOT_TOKEN)이 없습니다.")
    if not allowed:
        raise ConfigError(".env 에 TRADE_ALLOWED_CHAT_IDS(본인 텔레그램 chat id)가 없습니다.")

    return Settings(mode, app_key, app_secret, account, product, tg_token, allowed)


# ---------------------------------------------------------------------------
# 매매 규칙
# ---------------------------------------------------------------------------
DEFAULT_TRADE_CONFIG: dict = {
    "targets": [],
    "dry_run": True,
    "approval_mode": "manual",
    "approval_timeout_sec": 180,
    "check_interval_sec": 60,
    "trading_hours": {"start": "09:05", "end": "15:15"},
    "order_type": "market",
    "max_slippage_pct": 1.0,
    "risk": {
        "max_amount_per_order": 1_000_000,
        "max_positions": 3,
        "max_orders_per_day": 10,
        "daily_loss_limit": 300_000,
        "signal_cooldown_min": 30,
    },
    "strategy": {
        "ma_days": 20,
        "buy_amount": 1_000_000,
        "stop_loss_pct": 3.0,
        "take_profit_pct": 5.0,
        "sell_below_ma": False,
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if k.startswith("_"):
            continue
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            out[k] = _merge(base[k], v)
        else:
            out[k] = v
    return out


def resolve_targets(targets: list[str], watchlist: dict) -> list[dict]:
    """trade_config 의 대상(종목명 또는 코드)을 관심종목에서 찾습니다. 관심종목 밖 종목은 거부합니다."""
    domestic = watchlist.get("domestic", [])
    by_code = {d["code"]: d for d in domestic}
    by_name = {"".join(d["name"].split()).upper(): d for d in domestic}
    resolved, unknown = [], []
    for t in targets:
        key = str(t).strip()
        item = by_code.get(key) or by_name.get("".join(key.split()).upper())
        if item is None:
            unknown.append(key)
        elif item not in resolved:
            resolved.append({"code": item["code"], "name": item["name"]})
    if unknown:
        raise ConfigError("관심종목(watchlist.json)에 없는 매매 대상: " + ", ".join(unknown))
    return resolved


def load_trade_config(path: Path = TRADE_CONFIG_PATH, watchlist_path: Path = WATCHLIST_PATH) -> dict:
    user = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    cfg = _merge(DEFAULT_TRADE_CONFIG, user)
    watchlist = json.loads(watchlist_path.read_text(encoding="utf-8"))
    cfg["targets"] = resolve_targets(cfg.get("targets", []), watchlist)
    if not cfg["targets"]:
        raise ConfigError("trade_config.json 의 targets 에 매매할 관심종목을 1개 이상 넣어 주세요.")
    if cfg["approval_mode"] not in ("manual", "auto_sell_only", "auto"):
        raise ConfigError("approval_mode 는 manual / auto_sell_only / auto 중 하나입니다.")
    return cfg
