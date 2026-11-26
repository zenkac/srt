"""가짜 텔레그램 서버를 띄우고, 진짜 백그라운드 봇 프로세스(korail-macro bot start --simulate)와
HTTP 로 대화하면서 친구 한 명의 전체 흐름을 재현한다. (실제 텔레그램/코레일 접속 없음)"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

lock = threading.Condition()
updates, events, counters = [], [], {"update": 1, "msg": 100}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/_inject":
            with lock:
                payload["update_id"] = counters["update"]
                counters["update"] += 1
                updates.append(payload)
                lock.notify_all()
            return self._json({"ok": True})
        method = self.path.rsplit("/", 1)[-1]
        if method == "getMe":
            return self._json({"ok": True, "result": {"id": 999, "is_bot": True, "username": "fake_korail_bot"}})
        if method == "getUpdates":
            offset, deadline = payload.get("offset") or 0, time.time() + min(payload.get("timeout", 0), 3)
            with lock:
                while True:
                    pending = [u for u in updates if u["update_id"] >= offset]
                    if pending or time.time() >= deadline:
                        break
                    lock.wait(0.1)
            return self._json({"ok": True, "result": pending})
        with lock:
            if method == "sendMessage":
                mid = counters["msg"]
                counters["msg"] += 1
                events.append({"kind": "send", "chat": payload["chat_id"], "mid": mid, "text": payload["text"],
                               "markup": payload.get("reply_markup"), "silent": payload.get("disable_notification")})
                return self._json({"ok": True, "result": {"message_id": mid, "chat": {"id": payload["chat_id"]}}})
            if method == "editMessageText":
                events.append({"kind": "edit", "chat": payload["chat_id"], "mid": payload["message_id"],
                               "text": payload["text"], "markup": payload.get("reply_markup")})
            elif method == "deleteMessage":
                events.append({"kind": "delete", "chat": payload["chat_id"], "mid": payload["message_id"]})
            elif method == "answerCallbackQuery":
                events.append({"kind": "answer", "text": payload.get("text")})
        return self._json({"ok": True, "result": True})


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def inject(update):
    requests.post(BASE + "/_inject", json=update, timeout=5)


def say(uid, name, text):
    mid = int(time.time() * 1000) % 10**9
    inject({"message": {"message_id": mid, "from": {"id": uid, "first_name": name},
                        "chat": {"id": uid, "type": "private"}, "text": text}})
    return mid


def texts(chat):
    with lock:
        return [e["text"] for e in events if e["kind"] in ("send", "edit") and e["chat"] == chat]


def wait_text(chat, needle, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        hits = [t for t in texts(chat) if needle in t]
        if hits:
            return hits[-1]
        time.sleep(0.1)
    raise AssertionError(f"❌ '{needle}' 를 {chat} 채팅에서 못 봤어. 마지막: {texts(chat)[-3:]}")


def press(uid, name, label, exact=False, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        with lock:
            current, order = {}, []
            for e in events:
                if e["kind"] in ("send", "edit") and e["chat"] == uid:
                    current[e["mid"]] = (e.get("markup") or {}).get("inline_keyboard")
                    order.append(e["mid"])
        for mid in reversed(order):
            for row in current.get(mid) or []:
                for b in row:
                    if (b["text"] == label) if exact else (label in b["text"]):
                        inject({"callback_query": {"id": str(time.time()), "from": {"id": uid, "first_name": name},
                                                   "message": {"message_id": mid, "chat": {"id": uid, "type": "private"}},
                                                   "data": b["callback_data"]}})
                        return
        time.sleep(0.1)
    raise AssertionError(f"❌ 버튼 '{label}' 못 찾음")




def cli(env, *args):
    return subprocess.run([sys.executable, "-m", "korail_macro", *args], env=env, capture_output=True, text=True,
                          timeout=60).stdout


@pytest.fixture
def bot_env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(
        json.dumps({"telegram_token": "123456:FAKE", "bot_admin_id": "1", "local_notify": False}), encoding="utf-8"
    )
    env = dict(os.environ, KORAIL_MACRO_HOME=str(home), KORAIL_MACRO_TELEGRAM_API=BASE, KORAIL_MACRO_SIM_ROUNDS="3",
               PYTHONPATH=REPO + os.pathsep + os.environ.get("PYTHONPATH", ""))
    assert "켰어" in cli(env, "bot", "start", "--simulate")
    yield env, home
    cli(env, "bot", "stop")


def test_friend_full_flow_over_http(bot_env):
    env, home = bot_env
    admin, friend = (1, "형"), (2, "철수")
    wait_text(1, "봇 켜졌어")

    say(*friend, "/start")
    wait_text(1, "쓰고 싶대")
    press(*admin, "✅ 승인")
    wait_text(2, "승인됐어")

    say(*friend, "🔑 계정")
    press(*friend, "등록하기")
    wait_text(2, "아이디 보내줘")
    say(*friend, "friend@example.com")
    wait_text(2, "비밀번호 보내줘")
    pw_mid = say(*friend, "pw!secret123")
    wait_text(2, "로그인 성공")
    with lock:
        assert any(e["kind"] == "delete" and e["mid"] == pw_mid for e in events)

    say(*friend, "🚄 새 예매")
    wait_text(2, "어디서 출발해")
    press(*friend, "서울", exact=True)
    wait_text(2, "어디로 가")
    press(*friend, "부산", exact=True)
    wait_text(2, "언제 가")
    press(*friend, "내일")
    wait_text(2, "몇 시 이후")
    press(*friend, "8시", exact=True)
    wait_text(2, "몇 명이야")
    say(*friend, "2,1")
    wait_text(2, "좌석은")
    press(*friend, "일반실 우선", exact=True)
    wait_text(2, "노릴 열차를 눌러줘")
    press(*friend, "08:30")
    wait_text(2, "✅ KTX 115")
    press(*friend, "08:00")
    wait_text(2, "✅ KTX 115 → KTX 113")
    press(*friend, "다 골랐어")
    wait_text(2, "얼마나 자주")
    press(*friend, "빠르게")
    wait_text(2, "이대로 시작할까")
    press(*friend, "🚀 시작")
    wait_text(2, "시작했어")

    success = wait_text(2, "🎉 예약 성공", timeout=60)
    assert "KTX 115" in success and "결제기한" in success and "3석" in success
    assert not [t for t in texts(1) if "🎉 예약 성공" in t]

    say(*friend, "📋 내 예매")
    assert "예약 성공" in wait_text(2, "📋 예매 현황")

    bot_log = (home / "bot" / "logs" / "_bot.log").read_text(encoding="utf-8")
    sent = "\n".join(texts(1) + texts(2))
    assert "pw!secret123" not in sent and "pw!secret123" not in bot_log and "123456:FAKE" not in bot_log
