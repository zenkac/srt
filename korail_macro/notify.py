"""폰/PC 알림 보내기.

- ntfy     : ntfy 앱 설치 → 토픽 구독만 하면 끝. 계정 필요 없음 (추천)
- 텔레그램  : 봇 만들어서 나한테 메시지 보내기
- 로컬     : Termux(안드로이드) / macOS / Linux 데스크톱 알림
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from typing import Callable

import requests

from .config import Config

LOW, DEFAULT, HIGH, URGENT = "low", "default", "high", "urgent"
NTFY_PRIORITY = {LOW: 2, DEFAULT: 3, HIGH: 4, URGENT: 5}


class NtfyNotifier:
    name = "ntfy"

    def __init__(self, topic: str, server: str = "https://ntfy.sh", session: requests.Session | None = None):
        self.topic = topic
        self.server = (server or "https://ntfy.sh").rstrip("/")
        self.session = session or requests.Session()

    def send(self, title: str, message: str, priority: str = DEFAULT) -> None:
        # 헤더로 보내면 한글 제목이 깨져서 JSON 방식으로 보낸다
        payload = {
            "topic": self.topic,
            "title": title,
            "message": message,
            "priority": NTFY_PRIORITY.get(priority, 3),
            "tags": ["steam_locomotive"],
        }
        resp = self.session.post(self.server, json=payload, timeout=10)
        resp.raise_for_status()


class NotifyError(Exception):
    pass


def _telegram_call(method: Callable, token: str, api: str, **kwargs) -> requests.Response:
    """텔레그램 API 호출. 오류 메시지에 봇 토큰이 찍히지 않게 가린다."""
    try:
        resp = method(f"https://api.telegram.org/bot{token}/{api}", timeout=10, **kwargs)
        resp.raise_for_status()
        return resp
    except requests.RequestException as e:
        raise NotifyError(str(e).replace(token, "<토큰>")) from None


class TelegramNotifier:
    name = "텔레그램"

    def __init__(self, token: str, chat_id: str, session: requests.Session | None = None):
        self.token = token
        self.chat_id = chat_id
        self.session = session or requests.Session()

    def send(self, title: str, message: str, priority: str = DEFAULT) -> None:
        _telegram_call(
            self.session.post,
            self.token,
            "sendMessage",
            json={
                "chat_id": self.chat_id,
                "text": f"{title}\n\n{message}" if message else title,
                "disable_notification": priority == LOW,
            },
        )

    @staticmethod
    def find_chat_id(token: str, session: requests.Session | None = None) -> str | None:
        """봇한테 최근에 말 건 사람의 chat_id 를 찾는다 (설정 도우미용)."""
        session = session or requests.Session()
        resp = _telegram_call(session.get, token, "getUpdates")
        for update in reversed(resp.json().get("result", [])):
            msg = update.get("message") or update.get("edited_message") or {}
            chat = msg.get("chat") or {}
            if "id" in chat:
                return str(chat["id"])
        return None


class LocalNotifier:
    """이 기기 자체 알림. 되는 환경에서만 켜진다."""

    name = "기기 알림"

    def __init__(self) -> None:
        self.kind = self.detect()

    @staticmethod
    def detect() -> str | None:
        if shutil.which("termux-notification"):
            return "termux"
        if sys.platform == "darwin" and shutil.which("osascript"):
            return "mac"
        if sys.platform.startswith("linux") and shutil.which("notify-send"):
            return "linux"
        return None

    @property
    def available(self) -> bool:
        return self.kind is not None

    def send(self, title: str, message: str, priority: str = DEFAULT) -> None:
        if self.kind == "termux":
            cmd = ["termux-notification", "--id", "korail-macro", "--title", title, "--content", message]
            if priority in (HIGH, URGENT):
                cmd += ["--priority", "max", "--sound", "--vibrate", "600,300,600,300,600"]
        elif self.kind == "mac":
            esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
            cmd = ["osascript", "-e", f'display notification "{esc(message)}" with title "{esc(title)}" sound name "Glass"']
        elif self.kind == "linux":
            cmd = ["notify-send", "-u", "critical" if priority in (HIGH, URGENT) else "normal", title, message]
        else:
            return
        subprocess.run(cmd, check=False, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class MultiNotifier:
    """설정된 알림 전부에 보낸다. 알림이 실패해도 매크로는 절대 안 멈춘다."""

    def __init__(self, notifiers: list, log: Callable[[str], None] | None = None):
        self.notifiers = notifiers
        self.log = log or (lambda msg: None)

    @property
    def names(self) -> list:
        return [n.name for n in self.notifiers]

    def send(self, title: str, message: str = "", priority: str = DEFAULT) -> bool:
        ok = False
        for n in self.notifiers:
            try:
                n.send(title, message, priority)
                ok = True
            except Exception as e:  # noqa: BLE001 - 알림 실패가 매크로를 죽이면 안 됨
                self.log(f"⚠️ {n.name} 알림 실패: {e.__class__.__name__}: {e}")
        return ok


def build_notifier(cfg: Config, log: Callable[[str], None] | None = None) -> MultiNotifier:
    notifiers: list = []
    if cfg.ntfy_topic:
        notifiers.append(NtfyNotifier(cfg.ntfy_topic, cfg.ntfy_server))
    if cfg.telegram_token and cfg.telegram_chat_id:
        notifiers.append(TelegramNotifier(cfg.telegram_token, cfg.telegram_chat_id))
    if cfg.local_notify:
        local = LocalNotifier()
        if local.available:
            notifiers.append(local)
    return MultiNotifier(notifiers, log)
