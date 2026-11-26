"""진짜로 백그라운드 프로세스를 띄워서 (가짜 서버로) 끝까지 돌려 본다."""

from __future__ import annotations

import time

import pytest

from helpers import make_job
from korail_macro.daemon import effective_status, is_running, pid_alive, start_background, stop_job
from korail_macro.jobs import JobStore, Target


def wait_for(predicate, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.2)
    return False


def far_future_job(**kw):
    # 실제 시계 기준으로 아직 출발 안 한 열차여야 하니 내년 날짜로
    year = time.localtime().tm_year + 1
    return make_job(
        date=f"{year}1225",
        targets=[Target("00113", "080000", "KTX 113")],
        simulate=True,
        interval=(0.05, 0.1),
        **kw,
    )


def test_background_job_runs_until_reserved(monkeypatch):
    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "3")
    store = JobStore()
    job = far_future_job(id="bg0001")
    store.save(job)

    proc = start_background(store, job.id)
    assert wait_for(lambda: store.read_state(job.id).get("status") == "reserved")
    proc.wait(timeout=10)
    state = store.read_state(job.id)
    assert state["reservation"]["rsv_id"]
    assert state["attempts"] >= 4
    log = store.log_path(job.id).read_text(encoding="utf-8")
    assert "예약 성공" in log


def test_background_job_can_be_stopped(monkeypatch):
    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "1000000")
    store = JobStore()
    job = far_future_job(id="bg0002")
    store.save(job)

    proc = start_background(store, job.id)
    assert wait_for(lambda: store.read_state(job.id).get("status") == "running")
    assert is_running(store.read_state(job.id))
    pid = store.read_state(job.id)["pid"]

    assert stop_job(store, job.id) == "멈췄어"
    proc.wait(timeout=10)
    assert not pid_alive(pid)
    assert effective_status(store.read_state(job.id)) == "stopped"
    assert not store.stop_requested(job.id)


def test_dead_process_is_detected():
    store = JobStore()
    store.save(far_future_job(id="bg0003"))
    store.write_state("bg0003", status="running", pid=999999)
    assert effective_status(store.read_state("bg0003")) == "dead"
    assert stop_job(store, "bg0003") == "이미 안 돌고 있어"


@pytest.mark.parametrize("pid", [None, 0, -1])
def test_pid_alive_handles_bad_values(pid):
    assert not pid_alive(pid)
