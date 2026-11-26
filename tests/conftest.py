from __future__ import annotations

import io

import pytest

from helpers import FakeClock, RecordingNotifier
from korail_macro.macro import Reporter


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """테스트가 진짜 ~/.korail-macro 를 건드리지 않게."""
    monkeypatch.setenv("KORAIL_MACRO_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KORAIL_ID", raising=False)
    monkeypatch.delenv("KORAIL_PW", raising=False)
    return tmp_path / "home"


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def notifier():
    return RecordingNotifier()


@pytest.fixture
def reporter():
    return Reporter(stream=io.StringIO(), interactive=False, tick_every=0)
