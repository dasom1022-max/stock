# 관심종목 자동매매 (한국투자증권 KIS Open API + 텔레그램 승인)

관심종목(`watchlist.json`) 중 `trade_config.json`에 적은 종목만 대상으로,
규칙에 맞는 신호가 나오면 **텔레그램으로 [✅ 승인] [❌ 거절] 버튼**을 보내고, 승인했을 때만 주문합니다.
미니PC(Windows)에서 상시 실행하는 프로그램이며, GitHub Actions 에서는 돌리지 않습니다.

## 흐름
1. 장중(기본 09:05~15:15, 평일)에 1분마다 대상 종목 현재가·잔고 조회
2. `trader/strategy.py` 규칙으로 매수/매도 신호 판단
3. 리스크 점검(1회 주문 한도, 최대 보유 종목 수, 일일 주문 횟수, 일일 손실 한도, 예수금)
4. 텔레그램 승인 요청 → 3분 안에 승인하지 않으면 자동 취소
5. 승인 시 **가격·잔고를 다시 조회**해 가격이 1% 넘게 움직였거나 한도를 넘으면 주문하지 않음
6. 주문 결과를 텔레그램으로 알리고 `trader_state/trades.csv`에 기록

## 안전장치
- 기본은 **모의투자**. 실전은 `.env`에 `KIS_MODE=live` 와 `KIS_LIVE_CONFIRM=YES_REAL_MONEY` 를 **둘 다** 적어야 켜짐
- `trade_config.json` 의 `"dry_run": true`(기본) = **관찰 모드**: 신호·승인 버튼은 오지만 실제 주문은 나가지 않음.
  며칠 지켜보고 신호·가격이 정상이면 `false` 로 바꾸고 재시작
- 본인 chat id 에서 온 버튼·명령만 처리, 프로그램 시작 전 쌓인 예전 버튼은 무시
- 같은 승인 버튼을 두 번 눌러도 주문은 한 번만
- `/stop` 즉시 정지(대기 신호 모두 취소), `/start` 재개
- 일일 손실 한도에 걸리면 그날 신규 매수만 중단(손절 매도는 계속 가능)
- 관심종목에 없는 종목은 매매 대상으로 넣을 수 없음

## 실전 계좌로 바로 쓰는 경우
1. KIS Developers → API신청에서 **실전 종합계좌(위탁)** 로 앱키·시크릿 발급
2. `.env`:
   ```
   KIS_MODE=live
   KIS_LIVE_APP_KEY=...
   KIS_LIVE_APP_SECRET=...
   KIS_LIVE_ACCOUNT_NO=12345678-01
   KIS_LIVE_CONFIRM=YES_REAL_MONEY
   ```
3. `--check` 로 점검 → 관찰 모드(`dry_run: true`)로 며칠 운영 → 이상 없으면 `dry_run: false`
4. 처음에는 `risk` 한도를 작게(기본: 1회 30만원, 보유 2종목, 하루 4건, 일일 손실 10만원)

## 텔레그램 명령어
`/status` 상태·잔고·오늘 손익 · `/pending` 승인 대기 목록 · `/stop` 정지 · `/start` 재개 · `/help`

## 미니PC 설치 (처음 한 번)
1. **KIS 모의투자 준비**: 한국투자증권 앱/홈페이지에서 모의투자 신청 →
   [KIS Developers](https://apiportal.koreainvestment.com) 에서 **모의투자용** 앱키·앱시크릿 발급
2. **매매용 텔레그램 봇**(권장): 텔레그램 @BotFather 에서 `/newbot` 으로 새 봇 생성 → 토큰 복사 →
   새 봇에게 아무 메시지나 보낸 뒤, 본인 chat id 확인(기존 브리핑 봇의 `TELEGRAM_CHAT_ID`와 같은 값)
3. **코드 받기** (PowerShell):
   ```powershell
   cd C:\claude
   git clone https://github.com/dasom1022-max/stock   # 이미 있으면: cd stock; git pull
   cd stock
   python -m venv .venv
   .venv\Scripts\pip install -r requirements-trader.txt
   copy .env.example .env
   notepad .env        # 키·계좌·봇토큰·chat id 입력 후 저장
   ```
4. **연결 점검**: `.venv\Scripts\python -m trader --check`
   → 토큰·잔고·시세·텔레그램이 모두 ✔ 이면 성공
5. **실행**: `run_trader.bat` 더블클릭 (창을 닫으면 종료)
6. **자동 시작(선택)**: 작업 스케줄러 → 기본 작업 만들기 → 트리거 "로그온할 때" → 동작 "프로그램 시작" → `C:\claude\stock\run_trader.bat`

## 규칙 바꾸기
- 대상 종목·승인 방식·한도: `trade_config.json`
- 매매 규칙 자체: `trader/strategy.py` (현재는 동작 검증용 **예시** 규칙: 20일선 상향 돌파 매수, 손절 -3%/익절 +5% 매도)
- 바꾼 뒤 프로그램 재시작

## 주의
- 이 저장소는 **공개 저장소**입니다. 앱키·시크릿·계좌번호·봇 토큰은 `.env`에만 쓰고, `.env`는 커밋되지 않습니다.
- 휴장일은 따로 판별하지 않습니다(그날은 시세가 움직이지 않아 신호가 거의 안 나오고, 주문은 증권사에서 거부됨).
- 시장가 주문 접수 ≠ 체결. 체결은 `/status` 의 보유 현황으로 확인하세요.
- tr_id·API 규격은 KIS 공지로 바뀔 수 있습니다(`trader/kis.py` 상단 `TR` 표만 고치면 됨).
- 오프라인 테스트: `python -m unittest discover -s tests -v`
