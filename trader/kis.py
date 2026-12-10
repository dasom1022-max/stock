"""한국투자증권 KIS Open API 클라이언트 (국내주식: 시세·일별시세·잔고·현금주문).

- 모의투자/실전은 서버·앱키·tr_id 가 모두 다릅니다. Settings.mode 로 자동 선택합니다.
- 접근토큰은 24시간 유효, 발급은 1분 1회 제한 → trader_state/ 에 캐시해 재사용합니다.
- 모의투자는 초당 호출 제한이 빡빡해 호출 간격을 강제로 둡니다.
- tr_id 는 KIS 공지로 바뀔 수 있습니다. 바뀌면 아래 TR 표 한 곳만 고치면 됩니다.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

from .config import Settings

BASE_URL = {
    "paper": "https://openapivts.koreainvestment.com:29443",
    "live": "https://openapi.koreainvestment.com:9443",
}

TR = {
    "buy": {"live": "TTTC0012U", "paper": "VTTC0012U"},
    "sell": {"live": "TTTC0011U", "paper": "VTTC0011U"},
    "balance": {"live": "TTTC8434R", "paper": "VTTC8434R"},
    "price": {"live": "FHKST01010100", "paper": "FHKST01010100"},
    "daily": {"live": "FHKST01010400", "paper": "FHKST01010400"},
}

RATE_LIMIT_CODES = {"EGW00201"}
TOKEN_EXPIRED_CODES = {"EGW00123", "EGW00121"}


class KISError(RuntimeError):
    pass


def _to_int(x) -> int:
    try:
        return int(float(str(x).replace(",", "") or 0))
    except ValueError:
        return 0


def _to_float(x) -> float:
    try:
        return float(str(x).replace(",", "") or 0)
    except ValueError:
        return 0.0


class KISClient:
    def __init__(self, settings: Settings, state_dir: Path):
        self.s = settings
        self.base = BASE_URL[settings.mode]
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.token_path = state_dir / f"kis_token_{settings.mode}.json"
        self.min_interval = 1.1 if settings.is_paper else 0.07
        self._last_call = 0.0
        self._lock = threading.Lock()
        self._token: str | None = None
        self._token_exp = 0.0
        self.http = requests.Session()

    # ------------------------------------------------------------------ token
    def _load_cached_token(self) -> None:
        if self.token_path.exists():
            try:
                data = json.loads(self.token_path.read_text(encoding="utf-8"))
                if data.get("app_key_tail") == self.s.app_key[-6:]:
                    self._token, self._token_exp = data["token"], float(data["expires_at"])
            except (ValueError, KeyError):
                pass

    def _issue_token(self) -> None:
        resp = self.http.post(
            f"{self.base}/oauth2/tokenP",
            json={"grant_type": "client_credentials", "appkey": self.s.app_key, "appsecret": self.s.app_secret},
            timeout=15,
        )
        data = resp.json() if resp.content else {}
        if resp.status_code != 200 or "access_token" not in data:
            raise KISError(f"토큰 발급 실패: {data.get('error_description') or data or resp.status_code}")
        self._token = data["access_token"]
        self._token_exp = time.time() + int(data.get("expires_in", 86400))
        self.token_path.write_text(
            json.dumps({"token": self._token, "expires_at": self._token_exp, "app_key_tail": self.s.app_key[-6:]}),
            encoding="utf-8",
        )

    def token(self) -> str:
        if self._token is None:
            self._load_cached_token()
        if self._token is None or time.time() > self._token_exp - 600:
            self._issue_token()
        return self._token  # type: ignore[return-value]

    # ---------------------------------------------------------------- request
    def _throttle(self) -> None:
        wait = self.min_interval - (time.time() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.time()

    def _request(self, method: str, path: str, tr_key: str, params=None, body=None) -> dict:
        tr_id = TR[tr_key][self.s.mode]
        for attempt in range(4):
            with self._lock:
                self._throttle()
                headers = {
                    "content-type": "application/json; charset=utf-8",
                    "authorization": f"Bearer {self.token()}",
                    "appkey": self.s.app_key,
                    "appsecret": self.s.app_secret,
                    "tr_id": tr_id,
                    "custtype": "P",
                }
                resp = self.http.request(method, self.base + path, headers=headers, params=params, json=body, timeout=15)
            try:
                data = resp.json()
            except ValueError:
                raise KISError(f"응답 해석 실패 ({resp.status_code}): {resp.text[:200]}")
            if data.get("rt_cd") == "0":
                return data
            code, msg = data.get("msg_cd", ""), data.get("msg1", "")
            if code in RATE_LIMIT_CODES and attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            if code in TOKEN_EXPIRED_CODES and attempt < 3:
                self._token = None
                self._token_exp = 0
                time.sleep(61)  # 토큰 발급 1분 1회 제한
                continue
            raise KISError(f"[{code}] {msg.strip()} (tr_id={tr_id})")
        raise KISError(f"재시도 초과 (tr_id={tr_id})")

    # ----------------------------------------------------------------- quotes
    def get_price(self, code: str) -> dict:
        data = self._request(
            "GET",
            "/uapi/domestic-stock/v1/quotations/inquire-price",
            "price",
            params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code},
        )
        o = data.get("output", {})
        return {
            "price": _to_int(o.get("stck_prpr")),
            "change_rate": _to_float(o.get("prdy_ctrt")),
            "volume": _to_int(o.get("acml_vol")),
        }

    def get_daily_closes(self, code: str) -> list[tuple[str, int]]:
        """최근 약 30거래일 종가 [(YYYYMMDD, 종가)] — 오래된 날짜가 앞."""
        data = self._request(
            "GET",
            "/uapi/domestic-stock/v1/quotations/inquire-daily-price",
            "daily",
            params={
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": code,
                "FID_PERIOD_DIV_CODE": "D",
                "FID_ORG_ADJ_PRC": "1",
            },
        )
        rows = [(r.get("stck_bsop_date", ""), _to_int(r.get("stck_clpr"))) for r in data.get("output", [])]
        rows = [r for r in rows if r[0] and r[1] > 0]
        return sorted(rows)

    # ---------------------------------------------------------------- account
    def get_balance(self) -> dict:
        data = self._request(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-balance",
            "balance",
            params={
                "CANO": self.s.cano,
                "ACNT_PRDT_CD": self.s.product_code,
                "AFHR_FLPR_YN": "N",
                "OFL_YN": "",
                "INQR_DVSN": "02",
                "UNPR_DVSN": "01",
                "FUND_STTL_ICLD_YN": "N",
                "FNCG_AMT_AUTO_RDPT_YN": "N",
                "PRCS_DVSN": "00",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            },
        )
        holdings = {}
        for r in data.get("output1", []):
            qty = _to_int(r.get("hldg_qty"))
            if qty <= 0:
                continue
            holdings[r.get("pdno")] = {
                "name": r.get("prdt_name", ""),
                "qty": qty,
                "avg_price": _to_float(r.get("pchs_avg_pric")),
                "price": _to_int(r.get("prpr")),
                "pnl_rate": _to_float(r.get("evlu_pfls_rt")),
            }
        summary = (data.get("output2") or [{}])[0]
        cash = _to_int(summary.get("prvs_rcdl_excc_amt")) or _to_int(summary.get("dnca_tot_amt"))
        return {"cash": cash, "total_eval": _to_int(summary.get("tot_evlu_amt")), "holdings": holdings}

    # ------------------------------------------------------------------ order
    def order(self, side: str, code: str, qty: int, price: int | None = None) -> str:
        """현금 매수/매도. price=None 이면 시장가. 주문번호를 반환합니다."""
        if side not in ("buy", "sell"):
            raise ValueError(side)
        if qty <= 0:
            raise ValueError("수량은 1주 이상이어야 합니다.")
        body = {
            "CANO": self.s.cano,
            "ACNT_PRDT_CD": self.s.product_code,
            "PDNO": code,
            "ORD_DVSN": "01" if price is None else "00",
            "ORD_QTY": str(int(qty)),
            "ORD_UNPR": "0" if price is None else str(int(price)),
        }
        data = self._request("POST", "/uapi/domestic-stock/v1/trading/order-cash", side, body=body)
        out = data.get("output", {})
        return f"{out.get('ODNO', '?')} ({out.get('ORD_TMD', datetime.now().strftime('%H%M%S'))})"
