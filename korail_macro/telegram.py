"""텔레그램 봇 API 최소 클라이언트 (requests 만 씀).

롱 폴링(getUpdates) 방식이라 공인 IP·도메인·포트 개방 없이 집 PC 나 폰에서도 봇을 돌릴 수 있다.
"""

from __future__ import annotations

import os
import time
from typing import Callable

import requests

# 직접 띄운 Bot API 서버를 쓸 때만 바꾸면 됨
API_BASE = os.environ.get("KORAIL_MACRO_TELEGRAM_API", "https://api.telegram.org").rstrip("/")


class TelegramError(Exception):
    def __init__(self, message: str, code: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def inline_keyboard(rows: list) -> dict:
    """[[(글자, 콜백데이터), ...], ...] → 메시지에 붙는 버튼."""
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows if row]}


def reply_keyboard(rows: list) -> dict:
    """폰 키보드 자리에 항상 떠 있는 메뉴 버튼."""
    return {"keyboard": [[{"text": t} for t in row] for row in rows], "resize_keyboard": True, "is_persistent": True}


class TelegramAPI:
    def __init__(self, token: str, transport: Callable[[str, dict, float], dict] | None = None):
        self.token = token
        self._transport = transport or self._http

    # ---------------------------------------------------------------- 저수준

    def _hide(self, text: str) -> str:
        return text.replace(self.token, "<토큰>") if self.token else text

    def _http(self, method: str, payload: dict, timeout: float) -> dict:
        url = f"{API_BASE}/bot{self.token}/{method}"
        try:
            resp = requests.post(url, json=payload, timeout=timeout)
        except requests.RequestException as e:
            raise TelegramError(f"텔레그램 연결 실패 ({e.__class__.__name__})") from None
        try:
            return resp.json()
        except ValueError:
            raise TelegramError(f"텔레그램 응답 이상 (HTTP {resp.status_code})", resp.status_code) from None

    def call(self, method: str, payload: dict | None = None, timeout: float = 20.0):
        data = self._transport(method, payload or {}, timeout)
        if not data.get("ok"):
            params = data.get("parameters") or {}
            raise TelegramError(
                self._hide(str(data.get("description") or "텔레그램 오류")),
                data.get("error_code"),
                params.get("retry_after"),
            )
        return data.get("result")

    def _call_retry(self, method: str, payload: dict):
        """너무 많이 보내서 429 가 오면 텔레그램이 시키는 만큼 쉬었다가 다시."""
        for attempt in range(3):
            try:
                return self.call(method, payload)
            except TelegramError as e:
                if e.retry_after is not None and attempt < 2:
                    time.sleep(min(float(e.retry_after), 30.0))
                    continue
                raise
        return None

    # ---------------------------------------------------------------- 기능

    def get_me(self) -> dict:
        return self.call("getMe")

    def delete_webhook(self) -> None:
        self.call("deleteWebhook", {"drop_pending_updates": False})

    def get_updates(self, offset: int | None = None, timeout: int = 10) -> list:
        payload: dict = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=timeout + 15) or []

    def send_message(self, chat_id, text: str, *, buttons: list | None = None, keyboard: dict | None = None,
                     silent: bool = False) -> dict:
        payload: dict = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if buttons is not None:
            payload["reply_markup"] = inline_keyboard(buttons)
        elif keyboard is not None:
            payload["reply_markup"] = keyboard
        if silent:
            payload["disable_notification"] = True
        return self._call_retry("sendMessage", payload) or {}

    def edit_message(self, chat_id, message_id: int, text: str, *, buttons: list | None = None) -> None:
        payload: dict = {"chat_id": chat_id, "message_id": message_id, "text": text, "disable_web_page_preview": True}
        if buttons is not None:
            payload["reply_markup"] = inline_keyboard(buttons)
        try:
            self._call_retry("editMessageText", payload)
        except TelegramError as e:
            if "not modified" not in str(e):  # 내용이 같으면 텔레그램이 오류를 주는데 무시
                raise

    def answer_callback(self, callback_id: str, text: str | None = None, alert: bool = False) -> None:
        payload: dict = {"callback_query_id": callback_id}
        if text:
            payload.update(text=text, show_alert=alert)
        try:
            self.call("answerCallbackQuery", payload)
        except TelegramError:
            pass  # 오래된 버튼이면 실패하는데 상관없음

    def delete_message(self, chat_id, message_id: int) -> bool:
        try:
            self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
            return True
        except TelegramError:
            return False

    def set_commands(self, commands: list) -> None:
        self.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in commands]})
