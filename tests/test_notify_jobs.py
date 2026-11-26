from __future__ import annotations

import json
import os
import stat

import pytest
import requests

from helpers import make_job
from korail_macro.config import Config, config_path, load_config, save_config
from korail_macro.jobs import JobNotFound, JobStore, Target
from korail_macro.notify import MultiNotifier, NotifyError, NtfyNotifier, TelegramNotifier, build_notifier


class Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error for url: {self.url}")

    def json(self):
        return self._data


class Session:
    def __init__(self, status=200, data=None):
        self.calls = []
        self.status = status
        self.data = data

    def post(self, url, json=None, timeout=None):
        self.calls.append((url, json))
        r = Resp(self.status, self.data)
        r.url = url
        return r

    def get(self, url, timeout=None):
        self.calls.append((url, None))
        r = Resp(self.status, self.data)
        r.url = url
        return r


def test_ntfy_sends_utf8_json():
    s = Session()
    NtfyNotifier("korail-abc", "https://ntfy.example/", session=s).send("🎉 예약 성공", "KTX 101", "urgent")
    url, payload = s.calls[0]
    assert url == "https://ntfy.example"
    assert payload == {
        "topic": "korail-abc",
        "title": "🎉 예약 성공",
        "message": "KTX 101",
        "priority": 5,
        "tags": ["steam_locomotive"],
    }


def test_telegram_error_hides_token():
    s = Session(status=401)
    with pytest.raises(NotifyError) as exc:
        TelegramNotifier("123:SECRET", "42", session=s).send("t", "m")
    assert "SECRET" not in str(exc.value)


def test_telegram_find_chat_id():
    data = {"result": [{"message": {"chat": {"id": 1}}}, {"message": {"chat": {"id": 777}}}]}
    assert TelegramNotifier.find_chat_id("tok", session=Session(data=data)) == "777"


def test_multi_notifier_survives_failures():
    logs = []

    class Broken:
        name = "고장"

        def send(self, *a):
            raise RuntimeError("down")

    good = Session()
    multi = MultiNotifier([Broken(), NtfyNotifier("t", session=good)], log=logs.append)
    assert multi.send("제목", "내용") is True
    assert len(good.calls) == 1
    assert logs and "고장" in logs[0]


def test_build_notifier_from_config():
    cfg = Config(ntfy_topic="t", telegram_token="x", telegram_chat_id="1", local_notify=False)
    assert build_notifier(cfg).names == ["ntfy", "텔레그램"]
    assert build_notifier(Config(local_notify=False)).names == []


def test_config_saved_privately_and_env_override(monkeypatch):
    save_config(Config(korail_id="me@x.com", korail_pw="pw", ntfy_topic="t"))
    path = config_path()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text(encoding="utf-8"))["ntfy_topic"] == "t"

    monkeypatch.setenv("KORAIL_PW", "from-env")
    assert load_config().korail_pw == "from-env"
    assert load_config(apply_env=False).korail_pw == "pw"


def test_job_store_roundtrip_and_prefix_lookup():
    store = JobStore()
    job = make_job(id="a1b2c3", targets=[Target("00101", "080000", "KTX 101")], notify_only=True)
    store.save(job)
    loaded = store.load("a1b")
    assert loaded.to_dict() == job.to_dict()
    assert [j.id for j in store.list()] == ["a1b2c3"]

    store.write_state("a1b2c3", status="running", attempts=3)
    store.write_state("a1b2c3", attempts=4)
    state = store.read_state("a1b2c3")
    assert state["status"] == "running" and state["attempts"] == 4 and "updated_at" in state

    with pytest.raises(JobNotFound):
        store.load("zzz")
    store.delete("a1b2c3")
    assert store.list() == []


def test_job_validation():
    make_job().validate()
    with pytest.raises(ValueError):
        make_job(targets=[]).validate()
    with pytest.raises(ValueError):
        make_job(interval=(0.2, 0.5)).validate()  # 너무 빠름
    make_job(interval=(0.01, 0.02), simulate=True).validate()  # 연습 모드는 OK
    with pytest.raises(ValueError):
        make_job(targets=[Target(str(i), "080000", "x") for i in range(11)]).validate()
