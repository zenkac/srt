"""백그라운드 실행 관리 (윈도우 / macOS / Linux / 안드로이드 Termux)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .jobs import JobStore
from .timeutil import now_kst

RUNNING_STATES = ("starting", "running")
STALE_AFTER = 10 * 60  # 상태 갱신이 이만큼 없으면 죽은 걸로 본다


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        # 윈도우에서 os.kill(pid, 0) 은 프로세스를 죽여버리니까 WinAPI 로 확인
        import ctypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _age_seconds(iso: str | None) -> float:
    if not iso:
        return float("inf")
    try:
        return (now_kst() - datetime.fromisoformat(iso)).total_seconds()
    except ValueError:
        return float("inf")


def effective_status(state: dict) -> str:
    """상태 파일 + 실제 프로세스 생존 여부를 합쳐서 진짜 상태를 판단."""
    status = state.get("status") or "idle"
    if status not in RUNNING_STATES:
        return status
    if status == "starting" and not state.get("pid"):
        return "starting" if _age_seconds(state.get("updated_at")) < 30 else "dead"
    if pid_alive(state.get("pid")) and _age_seconds(state.get("updated_at")) < STALE_AFTER:
        return status
    return "dead"


def is_running(state: dict) -> bool:
    return effective_status(state) in RUNNING_STATES


def start_background(store: JobStore, job_id: str, *, args: list | None = None, home: Path | None = None) -> subprocess.Popen:
    """작업을 백그라운드 프로세스로 띄운다. (로그는 store.log_path(job_id))

    args 를 주면 `korail-macro <args>` 를 띄운다 (텔레그램 봇용). home 은 자식 프로세스의 데이터 폴더.
    """
    store.clear_stop(job_id)
    log_path = store.log_path(job_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    store.write_state(job_id, status="starting", pid=None, message="시작하는 중", started_at=now_kst().isoformat(timespec="seconds"))

    env = dict(os.environ)
    env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"})
    # 설치 안 하고 소스 폴더에서 바로 돌리는 경우에도 패키지를 찾을 수 있게
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = pkg_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["KORAIL_MACRO_HOME"] = str(home or store.root)

    cmd = [sys.executable, "-m", "korail_macro"] + (args or ["run", job_id, "--background"])
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200
        )
    else:
        kwargs["start_new_session"] = True  # 터미널 닫아도 안 죽게

    with open(log_path, "ab") as log:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=str(store.root),
            close_fds=True,
            **kwargs,
        )


def stop_job(store: JobStore, job_id: str, wait: float = 10.0) -> str:
    """정상 종료를 요청하고, 안 멈추면 강제로 끈다. 결과 설명을 돌려준다."""
    state = store.read_state(job_id)
    if not is_running(state):
        if state.get("status") in RUNNING_STATES:  # 프로세스가 죽었는데 상태만 남은 경우
            store.write_state(job_id, status="dead", message="프로세스가 이미 꺼져 있었어")
        store.clear_stop(job_id)
        return "이미 안 돌고 있어"

    store.request_stop(job_id)  # 실행 중인 매크로가 이 파일을 보고 스스로 깔끔하게 끝낸다
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        current = store.read_state(job_id)
        pid = current.get("pid")
        if current.get("status") not in RUNNING_STATES:
            store.clear_stop(job_id)
            return "멈췄어"
        if pid and not pid_alive(pid):
            store.write_state(job_id, status="stopped", message="멈춤")
            store.clear_stop(job_id)
            return "멈췄어"
        time.sleep(0.3)

    # 시간 안에 안 멈추면 강제 종료. (아직 켜지는 중이면 멈춤 파일을 남겨둬서 켜지자마자 끝나게 한다)
    pid = store.read_state(job_id).get("pid")
    if pid and pid_alive(pid):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass
    store.write_state(job_id, status="stopped", message="강제로 멈춤")
    return "강제로 멈췄어"
