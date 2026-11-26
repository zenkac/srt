"""korail-macro 명령어 / 대화형 메뉴."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import signal
import sys
import time
import unicodedata
from datetime import datetime, timedelta

from . import __version__
from .bot import BOT_PROC_ID, COMMANDS, KorailBot
from .config import Config, app_dir, config_path, load_config, save_config
from .daemon import effective_status, is_running, start_background, stop_job
from .inputs import mask, parse_passengers, parse_selection
from .jobs import MAX_TARGETS, SPEED_LABELS, SPEEDS, STATUS_LABELS, Job, JobNotFound, JobStore, Target
from .korail import (
    KorailClient,
    KorailError,
    LoginError,
    NetworkError,
    Passengers,
    SeatOption,
    TrainType,
    search_trains,
    seat_status,
)
from .macro import MacroRunner, Outcome, Reporter
from .notify import HIGH, LocalNotifier, NotifyError, TelegramNotifier, build_notifier
from .telegram import TelegramAPI, TelegramError
from .simulate import SimulatedKorail
from .stations import MAJOR_STATIONS, normalize_station, suggest_stations
from .timeutil import add_minutes, fmt_date, fmt_duration, fmt_time, now_kst, parse_date, parse_time



class Abort(Exception):
    """입력이 끊김 (EOF)."""


# =============================================================================== 입력 도우미


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # 이모지 못 찍는 콘솔에서도 안 죽게
        except (AttributeError, ValueError):
            pass
    if os.name == "nt":
        os.system("")  # 윈도우 콘솔에서 ANSI(줄 덮어쓰기) 켜기


def _input(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        raise Abort() from None


def ask(prompt, *, default=None, parse=None, given=None, show_default=None):
    """질문하고 parse 로 검증한다. given 이 있으면 묻지 않고 그 값을 쓴다."""
    parse = parse or (lambda s: s)
    if given is not None:
        return parse(str(given))
    hint = show_default if show_default is not None else default
    suffix = f" [{hint}]" if hint not in (None, "") else ""
    while True:
        raw = _input(f"  {prompt}{suffix}: ").strip()
        if not raw and default is not None:
            raw = str(default)
        try:
            return parse(raw)
        except ValueError as e:
            print(f"    ❌ {e}")


def choose(prompt, options, *, default=1, given=None):
    """options = [(값, 설명)] 중 하나를 고른다."""
    values = [v for v, _ in options]
    if given is not None:
        if given in values:
            return given
        raise ValueError(f"'{given}' 은(는) 없는 선택지야 ({', '.join(map(str, values))})")
    print(f"  {prompt}")
    for i, (_, label) in enumerate(options, 1):
        print(f"    {i}) {label}")

    def parse(s: str):
        if s.isdigit() and 1 <= int(s) <= len(options):
            return values[int(s) - 1]
        raise ValueError(f"1~{len(options)} 중에 골라줘")

    return ask("번호", default=str(default), parse=parse)


def confirm(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        raw = _input(f"  {prompt} ({hint}): ").strip().lower()
        if not raw:
            return default
        if raw in ("y", "yes", "ㅇ", "ㅇㅇ", "응", "어", "네", "예"):
            return True
        if raw in ("n", "no", "ㄴ", "ㄴㄴ", "아니", "아니오"):
            return False


def disp_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - disp_width(text))


def is_termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "")


# =============================================================================== 공통


def make_client(cfg: Config, simulate: bool):
    if simulate:
        return SimulatedKorail()
    return KorailClient(cfg.korail_id, cfg.korail_pw, version=cfg.api_version, user_agent=cfg.user_agent)


def print_trains(trains: list, start: int = 1) -> None:
    if start == 1:
        print(f"    {'No':>3}  {pad('열차', 16)}{pad('출발 → 도착', 16)}{pad('소요', 6)}{pad('일반실', 7)}특실")
    for i, tr in enumerate(trains, start):
        times = f"{fmt_time(tr.dep_time)} → {fmt_time(tr.arr_time)}"
        dur = fmt_duration(tr.dep_date, tr.dep_time, tr.arr_date or tr.dep_date, tr.arr_time)
        print(
            f"    {i:>3}  {pad(tr.label, 16)}{pad(times, 16)}{pad(dur, 6)}"
            f"{pad(seat_status(tr.general_seat), 7)}{seat_status(tr.special_seat)}"
        )


def explain_search_error(e: KorailError, dep: str, arr: str) -> None:
    print(f"  ❌ 조회 실패: {e.message}")
    if isinstance(e, NetworkError):
        print("     인터넷 연결이나 코레일 서버 상태를 확인해줘")
        return
    for name in (dep, arr):
        if name not in MAJOR_STATIONS:
            sugg = suggest_stations(name)
            if sugg:
                print(f"     혹시 '{name}' 말고 {', '.join(sugg)} ?")


# =============================================================================== new


def cmd_new(args) -> int:
    cfg = load_config()
    simulate = bool(args.simulate)
    if not simulate and not cfg.has_account:
        print("👋 처음이구나! 코레일 계정부터 설정하자.\n")
        if not setup_account(cfg):
            return 1
        cfg = load_config()
    client = make_client(cfg, simulate)
    store = JobStore()

    print("\n🚄 새 예매 매크로" + (" (🧪 연습 모드)" if simulate else ""))
    preset = {k: getattr(args, k) for k in ("dep", "arr", "date", "time", "people", "seat")}
    dep = arr = date_s = None
    hhmmss = None
    passengers = None
    seat = None
    train_type = TrainType.KTX if args.ktx else TrainType.ALL

    while True:
        dep = ask("출발역", default=dep, show_default=dep or "예: 서울", parse=normalize_station, given=preset["dep"])
        arr = ask("도착역", default=arr, show_default=arr or "예: 부산", parse=normalize_station, given=preset["arr"])
        if dep == arr:
            print("    ❌ 출발역이랑 도착역이 같아")
            preset.update(dep=None, arr=None)
            dep = arr = None
            continue
        today = now_kst().date()
        date_s = ask(
            "날짜 (1225 / 12/25 / 내일 / +3)",
            default=date_s or "오늘",
            show_default=fmt_date(date_s) if date_s else "오늘",
            parse=lambda s: parse_date(s, today),
            given=preset["date"],
        )
        t = ask(
            "몇 시 이후 열차? (8 / 0830 / 엔터=지금부터)",
            default=hhmmss or "",
            show_default=fmt_time(hhmmss) if hhmmss else "",
            parse=parse_time,
            given=preset["time"],
        )
        if t is None:
            t = now_kst().strftime("%H%M00") if date_s == today.strftime("%Y%m%d") else "000000"
        hhmmss = t
        passengers = ask(
            "인원 (1 / 2,1 = 어른2 어린이1 / 2,1,1 = +경로1)",
            default=passengers.describe() if passengers else "1",
            parse=parse_passengers,
            given=preset["people"],
        )
        if seat is None:
            seat = choose(
                "좌석 등급",
                [(o, o.label) for o in SeatOption],
                given=SeatOption(preset["seat"]) if preset["seat"] else None,
            )
        preset = dict.fromkeys(preset)  # 다시 묻게 되면 이번엔 직접 입력받기

        print(f"\n  🔍 {dep} → {arr} {fmt_date(date_s)} {fmt_time(hhmmss)} 이후 조회 중...")
        try:
            trains = search_trains(client, dep, arr, date_s, hhmmss, passengers, train_type)
        except LoginError as e:
            print(f"  ❌ 로그인 실패: {e.message}  →  korail-macro setup 으로 계정 확인해줘")
            return 1
        except KorailError as e:
            explain_search_error(e, dep, arr)
            if args.non_interactive or not confirm("다시 입력할래?"):
                return 1
            continue
        if not trains:
            print("  😶 그 시간 이후로 열차가 없어. 날짜나 시간을 바꿔보자")
            if args.non_interactive:
                return 1
            continue
        break

    picked = pick_trains(client, trains, dep, arr, date_s, passengers, train_type, given=args.trains)
    if picked is None:
        return 1
    targets = [Target(train_no=tr.train_no, dep_time=tr.dep_time, label=tr.label) for tr in picked]

    speed = choose(
        "두들기는 속도",
        [(k, SPEED_LABELS[k]) for k in ("normal", "fast", "slow")],
        given=args.speed,
    )
    job = Job(
        id=store.new_id(),
        dep=dep,
        arr=arr,
        date=date_s,
        targets=targets,
        passengers=passengers,
        seat=seat,
        train_type=train_type,
        interval=SPEEDS[speed],
        notify_only=bool(args.notify_only),
        simulate=simulate,
    )
    job.validate()
    store.save(job)

    print("\n  ✅ 준비 완료! (작업 ID: %s)" % job.id)
    for line in job.summary().splitlines():
        print(f"     {line}")
    ready_now = [tr.label for tr in picked if seat.pick(tr)]
    if ready_now:
        print(f"     💡 {', '.join(ready_now)} 은(는) 지금 자리가 있어서 바로 잡힐 거야")

    notifier = build_notifier(cfg)
    if not notifier.notifiers:
        print("\n  ⚠️ 알림 설정이 없어! 이대로면 예약돼도 폰으로 알림이 안 가.")
        if not args.non_interactive and confirm("지금 알림 설정할래?"):
            setup_notify(cfg)
            cfg = load_config()

    if args.fg:
        mode = "fg"
    elif args.bg:
        mode = "bg"
    else:
        mode = choose(
            "어떻게 돌릴까?",
            [("bg", "백그라운드로 (창 닫아도 계속 돎, 추천)"), ("fg", "이 창에서 (진행상황 실시간으로 보기, 창 닫으면 멈춤)")],
        )
    if mode == "bg":
        return launch_background(store, job)
    print()
    return run_job(store, job, cfg, background=False, show_summary=False)


def fetch_more(client, trains: list, dep, arr, date_s, passengers, train_type) -> list:
    """목록 마지막 열차 다음부터 더 불러와서 trains 에 붙인다. 새로 붙은 열차를 돌려준다."""
    last = max(tr.dep_time for tr in trains)
    cursor = add_minutes(last, 1)
    if cursor <= last:  # 자정 직전이라 더 갈 데가 없음
        return []
    more = search_trains(client, dep, arr, date_s, cursor, passengers, train_type)
    seen = {tr.train_no for tr in trains}
    new = [tr for tr in more if tr.train_no not in seen and tr.dep_date in ("", date_s)]
    trains.extend(new)
    return new


def pick_trains(client, trains, dep, arr, date_s, passengers, train_type, *, given=None):
    """열차 목록을 보여주고 노릴 열차를 고르게 한다. 고른 Train 목록(우선순위 순)을 돌려준다."""
    trains = list(trains)
    more = lambda: fetch_more(client, trains, dep, arr, date_s, passengers, train_type)  # noqa: E731

    if given:  # --trains 101,103 처럼 열차번호로 바로 지정
        wanted = [w.strip().lstrip("0") for w in str(given).split(",") if w.strip()]
        for _ in range(8):
            have = {tr.train_no.lstrip("0") for tr in trains}
            if all(w in have for w in wanted):
                break
            try:
                if not more():
                    break
            except KorailError:
                break
        by_no = {tr.train_no.lstrip("0"): tr for tr in trains}
        missing = [w for w in wanted if w not in by_no]
        if missing:
            print(f"  ❌ 이 열차는 목록에 없어: {', '.join(missing)}")
            return None
        if len(wanted) > MAX_TARGETS:
            print(f"  ❌ 열차는 최대 {MAX_TARGETS}개까지만 돼")
            return None
        return [by_no[w] for w in wanted]

    print()
    print_trains(trains)
    while True:
        raw = _input("\n  노릴 열차 번호 (먼저 쓴 게 우선순위 / 예: 3,1,5 또는 2-4 / m=더 늦은 열차 보기): ").strip()
        if raw.lower() in ("m", "ㅡ", "more", "더"):
            start = len(trains) + 1
            try:
                new = more()
            except KorailError as e:
                print(f"    ❌ 더 불러오기 실패: {e.message}")
                continue
            if new:
                print_trains(new, start=start)
            else:
                print("    더 늦은 열차는 없어")
            continue
        try:
            idx = parse_selection(raw, len(trains))
        except ValueError as e:
            print(f"    ❌ {e}")
            continue
        return [trains[i] for i in idx]


# =============================================================================== run / start


def launch_background(store: JobStore, job: Job) -> int:
    state = store.read_state(job.id)
    if is_running(state):
        print(f"  이미 백그라운드에서 돌고 있어 (작업 {job.id})")
        return 0
    proc = start_background(store, job.id)
    # 진짜 잘 켜졌는지 몇 초 지켜본다
    for _ in range(20):
        time.sleep(0.2)
        if proc.poll() is not None or store.read_state(job.id).get("status") == "running":
            break
    status = effective_status(store.read_state(job.id))
    if status in ("reserved", "found"):
        print(f"\n  🎉 벌써 잡았어! (작업 {job.id}) → korail-macro list 로 확인해봐")
        return 0
    if proc.poll() is not None or status not in ("running", "starting"):
        print(f"  ❌ 백그라운드 실행이 바로 끝났어 (상태: {STATUS_LABELS.get(status, status)}). 로그 마지막 부분:")
        try:
            log_text = store.log_path(job.id).read_text(encoding="utf-8", errors="replace")
            for line in log_text.splitlines()[-15:]:
                print(f"     {line}")
        except OSError:
            pass
        return 1
    print(f"\n  🚀 백그라운드에서 두들기기 시작했어! (작업 ID: {job.id})")
    print("     상태 보기   korail-macro list")
    print(f"     로그 보기   korail-macro log {job.id} -f")
    print(f"     멈추기      korail-macro stop {job.id}")
    print("     이 창은 닫아도 돼. 잡히면 알림 보낼게 📱")
    if is_termux():
        print("     📌 Termux 는 'termux-wake-lock' 켜두고 배터리 최적화 꺼야 폰이 안 재워")
    return 0


def run_job(store: JobStore, job: Job, cfg: Config, *, background: bool, show_summary: bool = True) -> int:
    reporter = Reporter(sys.stdout, interactive=(not background and sys.stdout.isatty()))
    notifier = build_notifier(cfg, log=reporter.event)
    client = make_client(cfg, job.simulate)

    stop = {"flag": False}

    def _on_signal(signum, frame):  # noqa: ARG001
        stop["flag"] = True

    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    if not background:
        store.clear_stop(job.id)
    store.write_state(
        job.id,
        status="running",
        pid=os.getpid(),
        attempts=0,
        message="시작",
        started_at=now_kst().isoformat(timespec="seconds"),
        finished_at=None,
        reservation=None,
        mode="background" if background else "foreground",
    )

    if background:
        reporter.event(f"===== 작업 {job.id} 시작 (pid {os.getpid()}) =====")
    if show_summary:
        reporter.block(job.summary().splitlines())
    lo, hi = job.interval
    reporter.event(f"⏱  {lo:g}~{hi:g}초 간격으로 두들길게" + ("" if background else " · 멈추려면 Ctrl+C"))
    if notifier.notifiers:
        reporter.event("🔔 알림: " + ", ".join(notifier.names))
    else:
        reporter.event("⚠️ 알림 설정이 없어서 폰 알림은 안 가 (korail-macro setup)")

    last_write = {"t": 0.0}

    def on_progress(info: dict) -> None:
        now = time.monotonic()
        if now - last_write["t"] >= 5:
            last_write["t"] = now
            store.write_state(job.id, attempts=info["attempts"], message=info["message"])

    runner = MacroRunner(
        job,
        client,
        notifier,
        reporter,
        should_stop=lambda: stop["flag"] or store.stop_requested(job.id),
        on_progress=on_progress,
    )
    try:
        result = runner.run()
    except Exception as e:  # noqa: BLE001 - 예상 못 한 버그라도 상태/알림은 남긴다
        reporter.event(f"💥 예상 못 한 오류: {e!r}")
        notifier.send("💥 매크로가 오류로 꺼졌어", f"{job.title}\n{e!r}", HIGH)
        store.write_state(job.id, status="failed", message=f"예상 못 한 오류: {e!r}", finished_at=now_kst().isoformat(timespec="seconds"))
        raise
    store.write_state(
        job.id,
        status=result.outcome.value,
        attempts=result.attempts,
        message=result.message,
        finished_at=now_kst().isoformat(timespec="seconds"),
        reservation=result.reservation.to_dict() if result.reservation else None,
    )
    store.clear_stop(job.id)
    if result.outcome in (Outcome.RESERVED, Outcome.FOUND, Outcome.STOPPED):
        return 0
    return 2 if result.outcome is Outcome.EXPIRED else 1


def cmd_run(args) -> int:
    store = JobStore()
    job = store.load(args.job)
    cfg = load_config()
    # --background 는 start 가 이미 확인하고 띄운 거라 중복 검사 안 함
    if not args.background and is_running(store.read_state(job.id)):
        print(f"  이미 돌고 있는 작업이야. 멈추려면: korail-macro stop {job.id}")
        return 1
    if not job.simulate and not cfg.has_account:
        print("  ❌ 코레일 계정이 설정 안 돼 있어 → korail-macro setup")
        return 1
    return run_job(store, job, cfg, background=args.background)


def cmd_start(args) -> int:
    store = JobStore()
    job = store.load(args.job)
    cfg = load_config()
    if not job.simulate and not cfg.has_account:
        print("  ❌ 코레일 계정이 설정 안 돼 있어 → korail-macro setup")
        return 1
    return launch_background(store, job)


# =============================================================================== list / log / stop / rm


def cmd_list(args) -> int:  # noqa: ARG001
    store = JobStore()
    jobs = store.list()
    if not jobs:
        print("  아직 작업이 없어. `korail-macro new` 로 만들어봐")
        return 0
    print()
    for job in jobs:
        state = store.read_state(job.id)
        status = effective_status(state)
        print(f"  [{job.id}] {STATUS_LABELS.get(status, status)} · {job.title} · {job.passengers.describe()}")
        names = ", ".join(t.describe() for t in job.targets[:3])
        if len(job.targets) > 3:
            names += f" 외 {len(job.targets) - 3}개"
        print(f"           🎯 {names}")
        detail = f"시도 {int(state.get('attempts') or 0):,}회"
        if state.get("message"):
            detail += f" · {state['message']}".replace("\n", " ")
        print(f"           {detail}")
        rsv = state.get("reservation") or {}
        if status == "reserved" and rsv.get("pay_deadline"):
            try:
                deadline = datetime.fromisoformat(rsv["pay_deadline"]).strftime("%m/%d %H:%M")
            except ValueError:
                deadline = rsv["pay_deadline"]
            print(f"           ⏰ 결제기한 {deadline} (예약번호 {rsv.get('rsv_id', '?')})")
    print()
    return 0


def cmd_log(args) -> int:
    store = JobStore()
    job_id = store.resolve_id(args.job)
    path = store.log_path(job_id)
    if not path.exists():
        print("  로그가 아직 없어 (백그라운드로 돌린 적이 없나 봐)")
        return 0
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-args.lines :]:
        print(line)
    if not args.follow:
        return 0
    print("  ── 실시간으로 따라가는 중 (Ctrl+C 로 나가기) ──")
    with open(path, encoding="utf-8", errors="replace") as f:
        f.seek(0, os.SEEK_END)
        try:
            while True:
                line = f.readline()
                if line:
                    print(line, end="")
                    continue
                if not is_running(store.read_state(job_id)):
                    print("  ── 작업이 끝났어 ──")
                    return 0
                time.sleep(0.5)
        except KeyboardInterrupt:
            print()
    return 0


def cmd_stop(args) -> int:
    store = JobStore()
    if args.job == "all":
        ids = [j.id for j in store.list() if is_running(store.read_state(j.id))]
        if not ids:
            print("  돌고 있는 작업이 없어")
            return 0
    else:
        ids = [store.resolve_id(args.job)]
    for job_id in ids:
        print(f"  [{job_id}] {stop_job(store, job_id)}")
    return 0


def cmd_rm(args) -> int:
    store = JobStore()
    job_id = store.resolve_id(args.job)
    if is_running(store.read_state(job_id)):
        print(f"  돌고 있는 작업은 먼저 멈춰줘: korail-macro stop {job_id}")
        return 1
    store.delete(job_id)
    print(f"  🗑  [{job_id}] 지웠어")
    return 0


# =============================================================================== setup / check / notify


def setup_account(cfg: Config) -> bool:
    print("  🔑 코레일 계정 (회원번호 / 이메일 / 휴대폰번호 다 돼)")
    user_id = ask("아이디", default=cfg.korail_id or None, show_default=mask(cfg.korail_id) or None)
    while True:
        try:
            pw = getpass.getpass("  비밀번호 (입력해도 화면엔 안 보여): ")
        except EOFError:
            raise Abort() from None
        if pw:
            break
        if cfg.korail_pw and user_id == cfg.korail_id:
            pw = cfg.korail_pw  # 엔터만 치면 기존 비번 유지
            break
        print("    ❌ 비밀번호를 입력해줘")

    print("  로그인 확인 중...")
    client = KorailClient(user_id, pw, version=cfg.api_version, user_agent=cfg.user_agent)
    try:
        name = client.login()
        print(f"  ✅ {name or '회원'}님 로그인 성공!")
    except LoginError as e:
        print(f"  ❌ 로그인 실패: {e.message}")
        print("     ⚠️ 코레일은 비밀번호를 5번 틀리면 계정이 잠겨. 천천히 확인해줘")
        if confirm("다시 입력할래?", default=False):
            return setup_account(cfg)
        return False
    except KorailError as e:
        print(f"  ⚠️ 로그인 확인은 못 했어 ({e.message}). 일단 저장할게 — 나중에 `korail-macro check` 로 확인해줘")

    saved = load_config(apply_env=False)
    saved.korail_id, saved.korail_pw = client.user_id, pw
    path = save_config(saved)
    print(f"  💾 저장했어: {path} (나만 읽을 수 있는 권한)")
    return True


def setup_notify(cfg: Config) -> None:
    saved = load_config(apply_env=False)
    print("  🔔 알림 설정 — 예약되면 폰으로 바로 알려줄게")
    choice = choose(
        "어떤 걸로 받을래?",
        [
            ("ntfy", "ntfy 앱 (추천: 앱 깔고 토픽 구독만 하면 끝, 가입 X)"),
            ("telegram", "텔레그램 봇"),
            ("both", "둘 다"),
            ("skip", "지금은 안 할래"),
        ],
    )
    if choice in ("ntfy", "both"):
        topic = saved.ntfy_topic or f"korail-{secrets.token_hex(6)}"
        topic = ask("ntfy 토픽 이름", default=topic, parse=_valid_topic)
        saved.ntfy_topic = topic
        print("\n  📱 폰에서 할 일:")
        print("     1. 플레이스토어/앱스토어에서 'ntfy' 앱 설치")
        print(f"     2. + 버튼 → 토픽에 '{topic}' 입력 → 구독")
        print("     ⚠️ 토픽 이름을 아는 사람은 누구나 알림을 볼 수 있어서 랜덤 이름 그대로 쓰는 게 좋아\n")
        _input("  구독했으면 엔터!")
    if choice in ("telegram", "both"):
        print("\n  🤖 텔레그램 봇 만들기:")
        print("     1. 텔레그램에서 @BotFather 검색 → /newbot → 이름 정하면 토큰을 줘")
        token = ask("봇 토큰", default=saved.telegram_token or None, show_default=mask(saved.telegram_token) or None)
        saved.telegram_token = token
        print("     2. 방금 만든 봇이랑 대화창 열고 아무 말이나 보내")
        _input("  보냈으면 엔터!")
        chat_id = None
        try:
            chat_id = TelegramNotifier.find_chat_id(token)
        except (NotifyError, ValueError) as e:
            print(f"    ❌ 텔레그램 확인 실패: {e}")
        if chat_id:
            print(f"  ✅ 찾았어! chat_id = {chat_id}")
        else:
            chat_id = ask("chat_id 를 못 찾았어. 직접 입력해줘", default=saved.telegram_chat_id or None)
        saved.telegram_chat_id = chat_id
    if choice == "skip":
        print("  알겠어. 나중에 `korail-macro setup` 에서 할 수 있어")

    local = LocalNotifier()
    if local.available:
        print(f"  📳 이 기기 자체 알림({local.kind})도 같이 보낼게")
    elif is_termux():
        print("  💡 'pkg install termux-api' + Termux:API 앱 깔면 폰 자체 알림도 돼")
    save_config(saved)
    if choice != "skip" or local.available:
        send_test_notification(saved)


def _valid_topic(s: str) -> str:
    if not re.fullmatch(r"[-_A-Za-z0-9]{1,64}", s):
        raise ValueError("토픽 이름은 영문/숫자/-/_ 만 돼")
    return s


def send_test_notification(cfg: Config) -> bool:
    notifier = build_notifier(cfg)
    if not notifier.notifiers:
        print("  ⚠️ 설정된 알림이 없어 → korail-macro setup")
        return False
    ok = False
    for n in notifier.notifiers:
        try:
            n.send("🔔 korail-macro 테스트 알림", "이거 보이면 알림 설정 성공! 예약되면 이렇게 알려줄게 🚄", HIGH)
            print(f"  ✅ {n.name} 테스트 알림 보냈어")
            ok = True
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ {n.name} 알림 실패: {e}")
    if ok:
        print("     폰에 왔는지 확인해봐!")
    return ok


def cmd_setup(args) -> int:  # noqa: ARG001
    cfg = load_config(apply_env=False)
    print("\n⚙️  설정")
    if cfg.has_account:
        print(f"  지금 계정: {mask(cfg.korail_id)}")
    if not cfg.has_account or confirm("코레일 계정 다시 설정할래?", default=False):
        if not setup_account(cfg):
            return 1
    print()
    setup_notify(load_config(apply_env=False))
    print(f"\n  설정 파일: {config_path()}")
    return 0


def cmd_notify_test(args) -> int:  # noqa: ARG001
    return 0 if send_test_notification(load_config()) else 1


def cmd_check(args) -> int:
    cfg = load_config()
    if not args.simulate and not cfg.has_account:
        print("  ❌ 계정 설정부터: korail-macro setup")
        return 1
    client = make_client(cfg, args.simulate)
    print("\n🩺 코레일 연결 확인 (예약은 안 해)")
    print("  1) 로그인...", end=" ", flush=True)
    try:
        name = client.login()
        print(f"✅ {name or ''}님")
    except KorailError as e:
        print(f"❌ {e}")
        if not isinstance(e, LoginError):
            print("     → 네트워크 문제거나 코레일이 앱 방식을 바꾼 걸 수 있어 (README '코레일이 막았을 때')")
        return 1
    day = (now_kst().date() + timedelta(days=1)).strftime("%Y%m%d")
    print(f"  2) 조회 ({args.dep}→{args.arr} {fmt_date(day)} 08시 이후)...", end=" ", flush=True)
    try:
        trains = search_trains(client, args.dep, args.arr, day, "080000", Passengers(), TrainType.ALL)
        print(f"✅ {len(trains)}개")
        print_trains(trains[:5])
    except KorailError as e:
        print(f"❌ {e}")
        return 1
    print("  3) 예약 내역...", end=" ", flush=True)
    try:
        print(f"✅ 결제 대기 {len(client.reservations())}건")
    except KorailError as e:
        print(f"⚠️ {e}")
    print("\n  👍 다 정상! 매크로 돌려도 돼")
    return 0


# =============================================================================== 텔레그램 봇 (친구랑 같이 쓰기)


def bot_store() -> JobStore:
    return JobStore(app_dir() / "bot")


def _bot_ready(cfg: Config) -> bool:
    if cfg.telegram_token and cfg.bot_admin_id:
        return True
    print("  ❌ 봇 설정부터 해줘: korail-macro bot setup")
    return False


def _latest_sender(api: TelegramAPI):
    """봇한테 마지막으로 개인 메시지 보낸 사람 (id, 이름)."""
    for update in reversed(api.get_updates(timeout=0)):
        msg = update.get("message") or {}
        sender = msg.get("from") or {}
        if (msg.get("chat") or {}).get("type") == "private" and sender.get("id") and not sender.get("is_bot"):
            name = " ".join(p for p in (sender.get("first_name"), sender.get("last_name")) if p)
            return int(sender["id"]), name or str(sender["id"])
    return None


def cmd_bot_setup(args) -> int:  # noqa: ARG001
    saved = load_config(apply_env=False)
    print("\n🤖 텔레그램 봇 설정 — 친구들이 폰(텔레그램)으로 같이 쓰게 해줄게")
    print("   봇은 이 컴퓨터에서 돌고, 친구들은 각자 자기 코레일 계정으로 써.\n")
    token = saved.telegram_token
    if not (token and confirm(f"알림용으로 등록한 텔레그램 봇({mask(token)})을 그대로 쓸까?")):
        print("  1. 텔레그램에서 @BotFather 검색 → /newbot → 봇 이름 정하면 토큰을 줘")
        token = ask("봇 토큰", parse=lambda s: s if ":" in s else _raise("토큰 모양이 이상해 (숫자:영문 형태야)"))
    api = TelegramAPI(token)
    try:
        me = api.get_me()
        api.delete_webhook()
    except TelegramError as e:
        print(f"  ❌ 봇 확인 실패: {e}")
        return 1
    username = me.get("username", "")
    print(f"  ✅ 봇 확인: @{username}")

    print(f"\n  2. 이제 텔레그램에서 @{username} 한테 /start 보내줘 (보낸 사람이 관리자가 돼)")
    admin = None
    for _ in range(3):
        _input("  보냈으면 엔터!")
        try:
            admin = _latest_sender(api)
        except TelegramError as e:
            print(f"    ❌ 확인 실패: {e}")
            print("       (봇이 이미 켜져 있으면 korail-macro bot stop 하고 다시 해줘)")
            continue
        if admin:
            break
        print("    아직 메시지가 안 보여. 다시 보내고 엔터 눌러줘")
    if admin:
        admin_id, admin_name = admin
        print(f"  ✅ 관리자: {admin_name} (ID {admin_id})")
    else:
        admin_id = ask("텔레그램 ID 를 직접 입력해줘", parse=lambda s: s if s.isdigit() else _raise("숫자만 입력해줘"))

    saved.telegram_token = token
    saved.bot_admin_id = str(admin_id)
    if not saved.telegram_chat_id:
        saved.telegram_chat_id = str(admin_id)  # 혼자 쓰는 CLI 매크로 알림도 이 봇으로 받게
    save_config(saved)
    try:
        api.set_commands(COMMANDS)
    except TelegramError:
        pass
    print("\n  🎉 설정 끝!")
    print("     봇 켜기 (백그라운드)   korail-macro bot start")
    print(f"     친구한테 보낼 링크      https://t.me/{username}")
    print("     친구가 /start 하면 형한테 승인 요청이 와. 승인 누르면 끝!")
    return 0


def _raise(message: str):
    raise ValueError(message)


def cmd_bot_run(args) -> int:
    cfg = load_config()
    if not _bot_ready(cfg):
        return 1
    store = bot_store()
    if not args.background and is_running(store.read_state(BOT_PROC_ID)):
        print("  봇이 이미 백그라운드에서 돌고 있어 (korail-macro bot status)")
        return 1

    def log(message: str) -> None:
        print(f"[{now_kst():%m/%d %H:%M:%S}] {message}", flush=True)

    stop = {"flag": False}

    def _on_signal(signum, frame):  # noqa: ARG001
        stop["flag"] = True

    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    api = TelegramAPI(cfg.telegram_token)
    username = ""
    try:
        username = api.get_me().get("username", "")
    except TelegramError as e:
        log(f"⚠️ 봇 정보 확인 실패: {e}")
    if not args.background:
        store.clear_stop(BOT_PROC_ID)
    store.write_state(
        BOT_PROC_ID,
        status="running",
        pid=os.getpid(),
        started_at=now_kst().isoformat(timespec="seconds"),
        finished_at=None,
        message="봇 실행 중",
        username=username,
        simulate=bool(args.simulate),
    )
    bot = KorailBot(api, cfg, root=store.root, simulate=args.simulate, log=log)
    last = {"t": 0.0}

    def on_tick() -> None:
        if time.monotonic() - last["t"] >= 30:
            last["t"] = time.monotonic()
            store.write_state(BOT_PROC_ID, message="봇 실행 중")

    if not args.background:
        print(f"🤖 봇 켜졌어{f' (@{username})' if username else ''}! 멈추려면 Ctrl+C" + (" · 🧪 연습 모드" if args.simulate else ""))
    try:
        bot.run_forever(should_stop=lambda: stop["flag"] or store.stop_requested(BOT_PROC_ID), on_tick=on_tick)
    except KeyboardInterrupt:
        log("🛑 Ctrl+C — 돌던 작업은 잠깐 멈춰두고 다음에 켜면 이어서 할게")
        bot.jobs.shutdown()
    finally:
        store.write_state(BOT_PROC_ID, status="stopped", message="봇 꺼짐", finished_at=now_kst().isoformat(timespec="seconds"))
        store.clear_stop(BOT_PROC_ID)
    return 0


def cmd_bot_start(args) -> int:
    cfg = load_config()
    if not _bot_ready(cfg):
        return 1
    store = bot_store()
    if is_running(store.read_state(BOT_PROC_ID)):
        print("  봇은 이미 돌고 있어 👍 (korail-macro bot status)")
        return 0
    extra = ["--simulate"] if getattr(args, "simulate", False) else []
    proc = start_background(store, BOT_PROC_ID, args=["bot", "run", "--background"] + extra, home=app_dir())
    for _ in range(25):
        time.sleep(0.2)
        if proc.poll() is not None or store.read_state(BOT_PROC_ID).get("status") == "running":
            break
    if proc.poll() is not None:
        print("  ❌ 봇이 바로 꺼졌어. 로그 마지막 부분:")
        try:
            for line in store.log_path(BOT_PROC_ID).read_text(encoding="utf-8", errors="replace").splitlines()[-15:]:
                print(f"     {line}")
        except OSError:
            pass
        return 1
    username = store.read_state(BOT_PROC_ID).get("username")
    print(f"\n  🤖 봇을 백그라운드로 켰어!{f' (@{username})' if username else ''}")
    print("     상태 보기   korail-macro bot status")
    print("     로그 보기   korail-macro bot log -f")
    print("     끄기        korail-macro bot stop")
    if username:
        print(f"     친구 초대   https://t.me/{username}")
    print("     이 창은 닫아도 돼. 컴퓨터(폰)는 켜져 있어야 봇이 돌아 🙏")
    if is_termux():
        print("     📌 Termux 는 'termux-wake-lock' 켜두고 배터리 최적화 꺼야 폰이 안 재워")
    return 0


def cmd_bot_stop(args) -> int:  # noqa: ARG001
    store = bot_store()
    print("  봇 끄는 중... (돌던 작업은 다음에 켜면 이어서 해)")
    print(f"  {stop_job(store, BOT_PROC_ID, wait=40)}")
    return 0


def cmd_bot_status(args) -> int:  # noqa: ARG001
    cfg = load_config()
    store = bot_store()
    state = store.read_state(BOT_PROC_ID)
    status = effective_status(state)
    label = {"running": "🟢 켜져 있음", "starting": "⏳ 켜지는 중"}.get(status, "⚪ 꺼져 있음")
    print(f"\n🤖 텔레그램 봇: {label}" + (f" (@{state['username']})" if state.get("username") else ""))
    if not (cfg.telegram_token and cfg.bot_admin_id):
        print("   아직 설정 전이야 → korail-macro bot setup")
        return 0
    if state.get("started_at") and status == "running":
        try:
            print(f"   켜진 시각 {datetime.fromisoformat(state['started_at']):%m/%d %H:%M}")
        except ValueError:
            pass
    users_path = store.root / "users.json"
    try:
        users = json.loads(users_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        users = {}
    approved = sum(1 for u in users.values() if u.get("status") == "approved")
    pending = sum(1 for u in users.values() if u.get("status") == "pending")
    print(f"   사용자 {approved}명 승인" + (f" · {pending}명 대기 중 (텔레그램에서 승인해줘)" if pending else ""))
    running = []
    for job in store.list():
        job_state = store.read_state(job.id)
        if job_state.get("status") in ("running", "starting") and status == "running":
            who = users.get(job.owner, {}).get("name", job.owner)
            running.append(f"   - {who}: {job.title} · 시도 {int(job_state.get('attempts') or 0):,}회")
    print(f"   도는 작업 {len(running)}개")
    for line in running:
        print(line)
    return 0


def cmd_bot_log(args) -> int:
    path = bot_store().log_path(BOT_PROC_ID)
    if not path.exists():
        print("  아직 봇 로그가 없어 (korail-macro bot start 로 켜면 생겨)")
        return 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-args.lines :]:
        print(line)
    if not args.follow:
        return 0
    print("  ── 실시간으로 따라가는 중 (Ctrl+C 로 나가기) ──")
    with open(path, encoding="utf-8", errors="replace") as f:
        f.seek(0, os.SEEK_END)
        try:
            while True:
                line = f.readline()
                if line:
                    print(line, end="")
                else:
                    time.sleep(0.5)
        except KeyboardInterrupt:
            print()
    return 0


def cmd_bot(args) -> int:
    commands = {
        "setup": cmd_bot_setup,
        "run": cmd_bot_run,
        "start": cmd_bot_start,
        "stop": cmd_bot_stop,
        "status": cmd_bot_status,
        "log": cmd_bot_log,
    }
    return commands.get(args.bot_command or "status", cmd_bot_status)(args)


def bot_menu() -> None:
    while True:
        status = effective_status(bot_store().read_state(BOT_PROC_ID))
        print(f"\n🤖 텔레그램 봇 (친구랑 같이 쓰기) — {'🟢 켜져 있음' if status == 'running' else '⚪ 꺼져 있음'}")
        action = choose(
            "뭐 할까?",
            [
                ("setup", "봇 설정 (처음 한 번)"),
                ("start", "봇 켜기 (백그라운드)"),
                ("stop", "봇 끄기"),
                ("status", "상태 보기"),
                ("log", "로그 보기"),
                ("back", "뒤로"),
            ],
        )
        if action == "back":
            return
        cmd_bot(argparse.Namespace(bot_command=action, simulate=False, lines=30, follow=False, background=False))


# =============================================================================== 메뉴


def pick_job(store: JobStore, *, running_only: bool = False):
    jobs = store.list()
    if running_only:
        jobs = [j for j in jobs if is_running(store.read_state(j.id))]
    if not jobs:
        print("  " + ("돌고 있는 작업이 없어" if running_only else "작업이 없어"))
        return None
    options = [(j.id, f"[{j.id}] {STATUS_LABELS.get(effective_status(store.read_state(j.id)), '')} {j.title}") for j in jobs]
    if running_only and len(jobs) > 1:
        options.append(("all", "전부"))
    return choose("어떤 작업?", options)


def menu() -> int:
    store = JobStore()
    while True:
        running = sum(1 for j in store.list() if is_running(store.read_state(j.id)))
        print(f"\n🚄 korail-macro {__version__} — 매진이면 계속 두들겨서 잡아줄게")
        if running:
            print(f"   (지금 {running}개 작업이 두들기는 중)")
        action = choose(
            "뭐 할까?",
            [
                ("new", "새 예매 매크로 만들기"),
                ("list", "작업 목록/상태 보기"),
                ("stop", "작업 멈추기"),
                ("log", "로그 보기"),
                ("setup", "설정 (계정/알림)"),
                ("check", "연결 확인 (로그인·조회 테스트)"),
                ("bot", "친구랑 같이 쓰기 (텔레그램 봇)"),
                ("demo", "연습 모드 (가짜 서버로 흐름 체험)"),
                ("quit", "나가기"),
            ],
        )
        try:
            if action == "quit":
                print("  👋 또 봐!")
                return 0
            if action in ("new", "demo"):
                cmd_new(build_parser().parse_args(["new"] + (["--simulate"] if action == "demo" else [])))
            elif action == "list":
                cmd_list(None)
            elif action == "stop":
                job_id = pick_job(store, running_only=True)
                if job_id:
                    cmd_stop(argparse.Namespace(job=job_id))
            elif action == "log":
                job_id = pick_job(store)
                if job_id:
                    cmd_log(argparse.Namespace(job=job_id, lines=30, follow=False))
            elif action == "setup":
                cmd_setup(None)
            elif action == "check":
                cmd_check(argparse.Namespace(simulate=False, dep="서울", arr="부산"))
            elif action == "bot":
                bot_menu()
        except (KorailError, TelegramError, ValueError, JobNotFound) as e:
            print(f"  ❌ {e}")


# =============================================================================== 진입점


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="korail-macro",
        description="코레일 매진 열차 빈자리 자동 예약 매크로. 그냥 실행하면 메뉴가 나와.",
    )
    p.add_argument("--version", action="version", version=f"korail-macro {__version__}")
    sub = p.add_subparsers(dest="command")

    s = sub.add_parser("new", help="새 예매 매크로 만들기 (대화형)")
    s.add_argument("--dep", help="출발역")
    s.add_argument("--arr", help="도착역")
    s.add_argument("--date", help="날짜 (1225, 내일, +3 ...)")
    s.add_argument("--time", help="몇 시 이후 (8, 0830 ...)")
    s.add_argument("--people", help="인원 (1 / 2,1 / 2,1,1 = 어른,어린이,경로)")
    s.add_argument("--seat", choices=[o.value for o in SeatOption], help="좌석 등급 옵션")
    s.add_argument("--ktx", action="store_true", help="KTX 계열만 조회")
    s.add_argument("--trains", help="노릴 열차번호 (예: 101,103). 주면 목록 선택 생략")
    s.add_argument("--speed", choices=list(SPEEDS), help="두들기는 속도")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--bg", action="store_true", help="바로 백그라운드로 실행")
    g.add_argument("--fg", action="store_true", help="바로 이 창에서 실행")
    s.add_argument("--notify-only", action="store_true", help="빈자리 나면 알림만 (예약은 안 함)")
    s.add_argument("--simulate", action="store_true", help="연습 모드 (가짜 서버)")
    s.add_argument("--non-interactive", action="store_true", help="오류 나면 다시 묻지 않고 종료")
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("run", help="작업을 이 창에서 실행")
    s.add_argument("job")
    s.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("start", help="작업을 백그라운드로 실행")
    s.add_argument("job")
    s.set_defaults(func=cmd_start)

    s = sub.add_parser("list", aliases=["ls", "status"], help="작업 목록/상태")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("log", help="작업 로그 보기")
    s.add_argument("job")
    s.add_argument("-n", "--lines", type=int, default=30)
    s.add_argument("-f", "--follow", action="store_true", help="실시간으로 따라가기")
    s.set_defaults(func=cmd_log)

    s = sub.add_parser("stop", help="작업 멈추기 (all = 전부)")
    s.add_argument("job")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("rm", help="작업 지우기")
    s.add_argument("job")
    s.set_defaults(func=cmd_rm)

    s = sub.add_parser("setup", help="계정/알림 설정")
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("notify-test", help="테스트 알림 보내기")
    s.set_defaults(func=cmd_notify_test)

    s = sub.add_parser("check", help="로그인·조회 테스트 (예약 안 함)")
    s.add_argument("--dep", default="서울")
    s.add_argument("--arr", default="부산")
    s.add_argument("--simulate", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("bot", help="텔레그램 봇 — 친구들이 폰으로 같이 쓰기")
    bot_sub = s.add_subparsers(dest="bot_command")
    bot_sub.add_parser("setup", help="봇 토큰 + 관리자 등록 (처음 한 번)")
    b = bot_sub.add_parser("run", help="이 창에서 봇 실행")
    b.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    b.add_argument("--simulate", action="store_true", help="연습 모드 (가짜 코레일 서버)")
    b = bot_sub.add_parser("start", help="백그라운드로 봇 켜기")
    b.add_argument("--simulate", action="store_true", help="연습 모드 (가짜 코레일 서버)")
    bot_sub.add_parser("stop", help="봇 끄기")
    bot_sub.add_parser("status", help="봇 상태")
    b = bot_sub.add_parser("log", help="봇 로그")
    b.add_argument("-n", "--lines", type=int, default=30)
    b.add_argument("-f", "--follow", action="store_true")
    s.set_defaults(func=cmd_bot)
    return p


def main(argv=None) -> int:
    _setup_console()
    args = build_parser().parse_args(argv)
    try:
        if not args.command:
            return menu()
        return args.func(args)
    except KeyboardInterrupt:
        print("\n  👋 그만할게")
        return 130
    except Abort:
        print("\n  입력이 끊겨서 종료할게")
        return 1
    except (JobNotFound, TelegramError, ValueError) as e:
        print(f"  ❌ {e}")
        return 1
