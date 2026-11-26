"""`korail-macro bot setup / status` 를 가짜 텔레그램으로 돌려 본다."""

from __future__ import annotations

import builtins

from korail_macro import cli
from korail_macro.config import load_config


class FakeTelegram:
    def __init__(self, token, transport=None):
        self.token = token
        self.commands = None

    def get_me(self):
        return {"username": "korail_test_bot"}

    def delete_webhook(self):
        pass

    def get_updates(self, offset=None, timeout=10):
        return [
            {"update_id": 1, "message": {"from": {"id": 5, "first_name": "단톡"}, "chat": {"type": "group"}}},
            {"update_id": 2, "message": {"from": {"id": 777, "first_name": "형"}, "chat": {"id": 777, "type": "private"}}},
        ]

    def set_commands(self, commands):
        self.commands = commands


def feed(monkeypatch, answers):
    it = iter(answers)
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(it))


def test_bot_setup_registers_admin(monkeypatch, capsys):
    monkeypatch.setattr(cli, "TelegramAPI", FakeTelegram)
    feed(monkeypatch, ["123456:ABCDEF", ""])  # 토큰 입력, /start 보내고 엔터
    assert cli.main(["bot", "setup"]) == 0
    cfg = load_config()
    assert cfg.telegram_token == "123456:ABCDEF"
    assert cfg.bot_admin_id == "777"
    assert cfg.telegram_chat_id == "777"  # 혼자 쓰는 매크로 알림도 같은 봇으로
    out = capsys.readouterr().out
    assert "https://t.me/korail_test_bot" in out


def test_bot_status_before_setup(capsys):
    assert cli.main(["bot", "status"]) == 0
    assert "설정 전" in capsys.readouterr().out


def test_bot_start_requires_setup(capsys):
    assert cli.main(["bot", "start"]) == 1
    assert "bot setup" in capsys.readouterr().out
