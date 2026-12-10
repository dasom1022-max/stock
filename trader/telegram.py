"""텔레그램 봇: 승인 버튼 발송, 명령어·버튼 응답 수신 (long polling).

허용된 chat id(본인) 에서 온 응답만 처리하고, 나머지는 무시합니다.
"""

from __future__ import annotations

import requests


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str, allowed_ids: set[int]):
        self.api = f"https://api.telegram.org/bot{token}"
        self.allowed = set(allowed_ids)
        self.offset: int | None = None
        self.http = requests.Session()

    def _call(self, method: str, timeout: float = 20, **payload) -> dict | list | bool:
        try:
            resp = self.http.post(f"{self.api}/{method}", json=payload, timeout=timeout)
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise TelegramError(f"{method} 실패: {exc}") from exc
        if not data.get("ok"):
            raise TelegramError(f"{method} 실패: {data.get('description')}")
        return data["result"]

    # ------------------------------------------------------------------ send
    def send(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> list[tuple[int, int]]:
        """허용된 모든 chat 으로 보냅니다. [(chat_id, message_id)] 반환."""
        sent = []
        for chat_id in self.allowed:
            payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
            if buttons:
                payload["reply_markup"] = {
                    "inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]
                }
            try:
                msg = self._call("sendMessage", **payload)
                sent.append((chat_id, msg["message_id"]))
            except TelegramError as exc:
                print(f"[telegram] 발송 실패 chat={chat_id}: {exc}")
        return sent

    def edit(self, chat_id: int, message_id: int, text: str) -> None:
        try:
            self._call("editMessageText", chat_id=chat_id, message_id=message_id, text=text)
        except TelegramError as exc:
            print(f"[telegram] 수정 실패: {exc}")

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self._call("answerCallbackQuery", callback_query_id=callback_id, text=text[:190])
        except TelegramError:
            pass

    # --------------------------------------------------------------- receive
    def skip_old_updates(self) -> None:
        """시작 전에 쌓인 예전 버튼·명령은 버립니다(오래된 승인이 실행되지 않도록)."""
        updates = self._call("getUpdates", offset=-1, timeout=0)
        if updates:
            self.offset = updates[-1]["update_id"] + 1

    def _allowed(self, chat_id, user_id) -> bool:
        return chat_id in self.allowed and user_id in self.allowed

    def poll(self, timeout: int = 5) -> list[dict]:
        payload = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if self.offset is not None:
            payload["offset"] = self.offset
        updates = self._call("getUpdates", timeout=timeout + 10, **payload)
        events = []
        for u in updates:
            self.offset = u["update_id"] + 1
            if "callback_query" in u:
                cq = u["callback_query"]
                msg = cq.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                user_id = (cq.get("from") or {}).get("id")
                if not self._allowed(chat_id, user_id):
                    self.answer_callback(cq["id"], "권한 없음")
                    continue
                events.append({
                    "type": "callback", "data": cq.get("data", ""), "callback_id": cq["id"],
                    "chat_id": chat_id, "message_id": msg.get("message_id"),
                })
            elif "message" in u:
                m = u["message"]
                chat_id = (m.get("chat") or {}).get("id")
                user_id = (m.get("from") or {}).get("id")
                text = (m.get("text") or "").strip()
                if text.startswith("/") and self._allowed(chat_id, user_id):
                    events.append({"type": "command", "text": text, "chat_id": chat_id})
        return events
