"""텔레그램 봇: 친구들이 폰(텔레그램)으로 각자 자기 코레일 계정으로 매크로를 걸고 알림을 받는다.

- 봇은 운영자(관리자)의 PC/폰 한 대에서 돈다. 친구들 작업도 전부 여기서 스레드로 돈다.
- 처음 온 사람은 관리자가 승인해야 쓸 수 있다.
- 비밀번호는 받자마자 채팅에서 지우고, 운영자 컴퓨터에 본인만 읽기 권한(600)으로 저장한다.
- 같은 IP 에서 여러 작업이 돌기 때문에 코레일 요청 전체에 최소 간격(Throttle)을 건다.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import traceback
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from .config import Config, app_dir, write_private
from .daemon import RUNNING_STATES, effective_status
from .inputs import mask, parse_passengers
from .jobs import MAX_TARGETS, SPEED_LABELS, SPEEDS, STATUS_LABELS, Job, JobNotFound, JobStore, Target
from .korail import (
    KorailClient,
    KorailError,
    LoginError,
    Passengers,
    SeatOption,
    Throttle,
    TrainType,
    normalize_user_id,
    search_trains,
)
from .macro import MacroRunner, Outcome, Reporter
from .notify import HIGH, LOW
from .simulate import SimulatedKorail
from .stations import MAJOR_STATIONS, normalize_station, suggest_stations
from .telegram import TelegramAPI, TelegramError, reply_keyboard
from .timeutil import WEEKDAYS, add_minutes, fmt_date, fmt_time, now_kst, parse_date, parse_time

BOT_PROC_ID = "_bot"  # 봇 프로세스 자체 상태를 JobStore 에 저장할 때 쓰는 이름

BOT_STATIONS = [
    "서울", "용산", "광명", "수원", "천안아산", "오송", "대전", "김천구미", "동대구",
    "경주", "울산(통도사)", "부산", "포항", "광주송정", "목포", "전주", "여수EXPO", "강릉",
]

MENU_NEW = "🚄 새 예매"
MENU_LIST = "📋 내 예매"
MENU_ACCOUNT = "🔑 계정"
MENU_HELP = "❓ 도움말"
MAIN_KEYBOARD = reply_keyboard([[MENU_NEW, MENU_LIST], [MENU_ACCOUNT, MENU_HELP]])

COMMANDS = [
    ("start", "메뉴 열기"),
    ("new", "새 예매 매크로 걸기"),
    ("list", "내 예매 진행상황"),
    ("account", "코레일 계정 등록/확인"),
    ("cancel", "입력 중인 거 취소"),
    ("help", "도움말"),
]

SEAT_SHORT = {
    SeatOption.GENERAL_FIRST: "일반실 우선",
    SeatOption.GENERAL_ONLY: "일반실만",
    SeatOption.SPECIAL_FIRST: "특실 우선",
    SeatOption.SPECIAL_ONLY: "특실만",
}

USER_STATUS = {"pending": "⏳ 대기", "approved": "✅ 승인", "blocked": "🚫 차단"}

# 메시지 → 할 일 (명령어든 아래 메뉴 버튼이든)
ACTIONS = {
    "/start": "start",
    "/menu": "start",
    "/help": "help",
    MENU_HELP: "help",
    "/cancel": "cancel",
    "취소": "cancel",
    "/new": "new",
    MENU_NEW: "new",
    "/list": "list",
    MENU_LIST: "list",
    "/account": "account",
    "/login": "account",
    MENU_ACCOUNT: "account",
    "/users": "users",
    "/jobs": "jobs",
}

LOGIN_FAIL_LIMIT = 3  # 코레일은 5번 틀리면 잠그니까 그 전에 막는다
LOGIN_LOCK_SECONDS = 30 * 60
MAX_PICK_TRAINS = 40

HELP_TEXT = (
    "🚄 코레일 빈자리 매크로 봇\n\n"
    f"1) {MENU_ACCOUNT} — 내 코레일 계정 등록 (비밀번호는 보내자마자 지워)\n"
    f"2) {MENU_NEW} — 구간·날짜 고르고 노릴 열차 누르면 끝. 매진이어도 빈자리 날 때까지 계속 두들겨\n"
    "3) 잡히면 여기로 바로 알림 → 코레일톡 앱에서 결제기한 안에 결제!\n"
    f"{MENU_LIST} — 진행상황 보기 / 멈추기\n"
    "/cancel — 입력 중인 거 취소\n\n"
    "⚠️ 개인 예매용으로만 써줘. 표 되팔기는 불법이야.\n"
    "🔒 비밀번호는 이 봇 운영자 컴퓨터에 저장돼. 운영자를 믿을 수 있을 때만 등록해줘."
)


def _now_iso() -> str:
    return now_kst().isoformat(timespec="seconds")


def _targets_text(job: Job) -> str:
    text = ", ".join(t.describe() for t in job.targets[:3])
    if len(job.targets) > 3:
        text += f" 외 {len(job.targets) - 3}개"
    return text


# =============================================================================== 사용자


@dataclass
class BotUser:
    id: int
    name: str = ""
    username: str = ""
    status: str = "pending"  # pending / approved / blocked
    is_admin: bool = False
    korail_id: str = ""
    korail_pw: str = ""
    korail_name: str = ""
    created_at: str = ""
    requested_at: str = ""

    @property
    def approved(self) -> bool:
        return self.status == "approved"

    @property
    def has_account(self) -> bool:
        return bool(self.korail_id and self.korail_pw)

    @property
    def display(self) -> str:
        return self.name + (f" (@{self.username})" if self.username else "")


class UserStore:
    """users.json — 친구들 코레일 계정이 들어 있어서 600 권한으로 저장."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._users: dict = {}
        known = {f.name for f in fields(BotUser)}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        for key, value in data.items():
            try:
                self._users[int(key)] = BotUser(**{k: v for k, v in value.items() if k in known})
            except (TypeError, ValueError):
                continue

    def get(self, uid: int) -> BotUser | None:
        return self._users.get(int(uid))

    def all(self) -> list:
        return list(self._users.values())

    def admins(self) -> list:
        return [u for u in self._users.values() if u.is_admin]

    def put(self, user: BotUser) -> None:
        with self._lock:
            self._users[int(user.id)] = user
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {str(k): asdict(u) for k, u in self._users.items()}
            write_private(self.path, json.dumps(payload, ensure_ascii=False, indent=2))


@dataclass
class Draft:
    """대화 중인 입력 상태 (메모리에만 둔다)."""

    kind: str  # "login" / "new"
    step: str
    token: str = field(default_factory=lambda: secrets.token_hex(2))  # 지난 버튼 구분용
    login_id: str = ""
    dep: str = ""
    arr: str = ""
    date: str = ""
    time: str = ""
    passengers: Passengers | None = None
    seat: SeatOption | None = None
    trains: list = field(default_factory=list)
    picked: list = field(default_factory=list)  # trains 인덱스, 누른 순서 = 우선순위
    speed: str = ""
    msg_id: int | None = None  # 지금 버튼이 달려 있는 질문 메시지


class ChatNotifier:
    """매크로 알림을 그 사람 텔레그램 채팅으로 보낸다."""

    name = "텔레그램 봇"
    names = ["텔레그램 봇"]

    def __init__(self, api: TelegramAPI, chat_id: int):
        self.api = api
        self.chat_id = chat_id

    @property
    def notifiers(self) -> list:
        return [self]

    def send(self, title: str, message: str = "", priority: str = "default") -> bool:
        try:
            self.api.send_message(self.chat_id, f"{title}\n\n{message}".strip(), silent=(priority == LOW))
            return True
        except TelegramError:
            return False


# =============================================================================== 작업 실행 (스레드)


class JobManager:
    def __init__(self, store: JobStore, make_client: Callable, make_notifier: Callable, log: Callable[[str], None]):
        self.store = store
        self.make_client = make_client
        self.make_notifier = make_notifier
        self.log = log
        self.shutting_down = threading.Event()
        self._lock = threading.Lock()
        self._running: dict = {}  # job_id -> (thread, stop_event, owner)

    def is_active(self, job_id: str) -> bool:
        with self._lock:
            entry = self._running.get(job_id)
        return bool(entry and entry[0].is_alive())

    def count_active(self, owner: str | None = None) -> int:
        with self._lock:
            entries = list(self._running.values())
        return sum(1 for thread, _, who in entries if thread.is_alive() and (owner is None or who == owner))

    def start(self, job: Job, user: BotUser) -> None:
        stop = threading.Event()
        self.store.clear_stop(job.id)
        self.store.write_state(
            job.id,
            status="running",
            pid=os.getpid(),
            attempts=0,
            message="시작",
            started_at=_now_iso(),
            finished_at=None,
            reservation=None,
            mode="bot",
        )
        thread = threading.Thread(target=self._run, args=(job, user, stop), name=f"job-{job.id}", daemon=True)
        with self._lock:
            self._running[job.id] = (thread, stop, job.owner)
        thread.start()

    def _run(self, job: Job, user: BotUser, stop: threading.Event) -> None:
        try:
            with open(self.store.log_path(job.id), "a", encoding="utf-8") as stream:
                reporter = Reporter(stream, interactive=False)
                reporter.event(f"===== 작업 {job.id} 시작 · {user.display} =====")
                last_write = [0.0]

                def on_progress(info: dict) -> None:
                    now = time.monotonic()
                    if now - last_write[0] >= 5:
                        last_write[0] = now
                        self.store.write_state(job.id, attempts=info["attempts"], message=info["message"])

                runner = MacroRunner(
                    job,
                    self.make_client(user, job),
                    self.make_notifier(user),
                    reporter,
                    should_stop=lambda: stop.is_set() or self.shutting_down.is_set() or self.store.stop_requested(job.id),
                    on_progress=on_progress,
                    announce_start=False,
                    announce_stop=False,
                )
                result = runner.run()
            status, message = result.outcome.value, result.message
            if result.outcome is Outcome.STOPPED and self.shutting_down.is_set() and not stop.is_set():
                status, message = "paused", "봇이 꺼져서 잠깐 멈춤 (다시 켜지면 이어서 함)"
            self.store.write_state(
                job.id,
                status=status,
                attempts=result.attempts,
                message=message,
                finished_at=_now_iso(),
                reservation=result.reservation.to_dict() if result.reservation else None,
            )
            self.log(f"🏁 작업 {job.id} ({user.display}) 끝: {status}")
        except Exception as e:  # noqa: BLE001 - 작업 하나가 죽어도 봇은 살아 있어야 함
            self.log(f"💥 작업 {job.id} 오류: {e!r}\n{traceback.format_exc()}")
            self.store.write_state(job.id, status="failed", message=f"예상 못 한 오류: {e!r}", finished_at=_now_iso())
            try:
                self.make_notifier(user).send("💥 매크로가 오류로 멈췄어", f"{job.title}\n{e!r}", HIGH)
            except Exception:  # noqa: BLE001
                pass
        finally:
            self.store.clear_stop(job.id)
            with self._lock:
                self._running.pop(job.id, None)

    def stop(self, job_id: str, wait: float = 3.0) -> bool:
        with self._lock:
            entry = self._running.get(job_id)
        if not entry:
            return True
        entry[1].set()
        entry[0].join(timeout=wait)
        return not entry[0].is_alive()

    def stop_owner(self, owner: str) -> int:
        with self._lock:
            ids = [jid for jid, (_, _, who) in self._running.items() if who == owner]
        for job_id in ids:
            self.stop(job_id, wait=1.0)
        return len(ids)

    def shutdown(self, wait: float = 15.0) -> None:
        self.shutting_down.set()
        with self._lock:
            threads = [entry[0] for entry in self._running.values()]
        deadline = time.monotonic() + wait
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def resume_all(self, users: UserStore, simulate: bool = False) -> list:
        """봇이 꺼지기 전에 돌던 작업을 다시 돌린다. (연습 모드 작업은 연습 모드 봇에서만)"""
        resumed = []
        for job in self.store.list():
            state = self.store.read_state(job.id)
            if state.get("status") not in ("running", "starting", "paused") or self.is_active(job.id):
                continue
            if job.simulate != simulate:
                if state.get("status") != "paused":
                    self.store.write_state(job.id, status="paused", message="연습/실전 모드가 달라서 대기 중")
                continue
            pid = state.get("pid")
            if pid and pid != os.getpid() and effective_status(state) == "running":
                continue  # 다른 봇 프로세스가 아직 돌리는 중
            user = users.get(int(job.owner)) if job.owner.isdigit() else None
            if not user or not user.approved or not (user.has_account or job.simulate):
                self.store.write_state(job.id, status="stopped", message="계정이나 권한이 없어서 멈춤")
                continue
            self.start(job, user)
            resumed.append((job, user))
        return resumed


# =============================================================================== 봇


class KorailBot:
    def __init__(
        self,
        api: TelegramAPI,
        cfg: Config,
        *,
        root: Path | None = None,
        simulate: bool = False,
        make_client: Callable | None = None,
        speeds: dict | None = None,
        log: Callable[[str], None] | None = None,
    ):
        self.api = api
        self.cfg = cfg
        self.root = Path(root) if root else app_dir() / "bot"
        self.simulate = simulate
        self.log = log or (lambda msg: None)
        self.users = UserStore(self.root / "users.json")
        self.store = JobStore(self.root)
        self.throttle = Throttle(cfg.bot_min_gap)
        self.make_client = make_client or self._default_client
        self.speeds = dict(speeds or SPEEDS)
        self.drafts: dict = {}
        self.login_failures: dict = {}
        self.offset: int | None = None
        self.jobs = JobManager(self.store, self._job_client, lambda u: ChatNotifier(self.api, u.id), self.log)
        self._ensure_admin()

    def _default_client(self, user: BotUser):
        """로그인 확인·열차 조회용 클라이언트."""
        if self.simulate:
            return SimulatedKorail()
        return self._real_client(user)

    def _job_client(self, user: BotUser, job: Job):
        """매크로 작업용 클라이언트. 연습 작업은 항상 가짜 서버로."""
        return SimulatedKorail() if job.simulate else self._real_client(user)

    def _real_client(self, user: BotUser) -> KorailClient:
        return KorailClient(
            user.korail_id,
            user.korail_pw,
            version=self.cfg.api_version,
            user_agent=self.cfg.user_agent,
            throttle=self.throttle,
        )

    def _ensure_admin(self) -> None:
        raw = str(self.cfg.bot_admin_id or "").strip()
        if not raw.lstrip("-").isdigit():
            return
        admin = self.users.get(int(raw)) or BotUser(id=int(raw), name="관리자", created_at=_now_iso())
        admin.status, admin.is_admin = "approved", True
        self.users.put(admin)

    # ------------------------------------------------------------------ 루프

    def run_forever(self, should_stop: Callable[[], bool] = lambda: False, on_tick: Callable[[], None] | None = None,
                    poll_timeout: int = 10) -> None:
        self._startup()
        backoff = 1.0
        while not should_stop():
            if on_tick:
                on_tick()
            try:
                updates = self.api.get_updates(self.offset, timeout=poll_timeout)
                backoff = 1.0
            except TelegramError as e:
                if e.code == 401:
                    self.log("❌ 봇 토큰이 틀렸어. korail-macro bot setup 다시 해줘")
                    break
                if e.code == 409:
                    self.log("⚠️ 같은 봇이 다른 곳에서도 돌고 있는 것 같아 (409). 하나만 켜줘")
                else:
                    self.log(f"⚠️ 텔레그램 연결 문제: {e} → {backoff:.0f}초 뒤 다시")
                end = time.monotonic() + backoff
                while time.monotonic() < end and not should_stop():
                    time.sleep(0.2)
                backoff = min(backoff * 2, 60.0)
                continue
            for update in updates:
                self.offset = int(update.get("update_id", 0)) + 1
                try:
                    self.handle(update)
                except Exception as e:  # noqa: BLE001 - 메시지 하나 때문에 봇이 죽으면 안 됨
                    self.log(f"💥 메시지 처리 중 오류: {e!r}\n{traceback.format_exc()}")
        self.log("🛑 봇 끄는 중... (돌던 작업은 다음에 켜면 이어서 함)")
        self.jobs.shutdown()

    def _startup(self) -> None:
        for call in (self.api.delete_webhook, lambda: self.api.set_commands(COMMANDS)):
            try:
                call()
            except TelegramError as e:
                self.log(f"⚠️ 텔레그램 초기 설정 실패: {e}")
        resumed = self.jobs.resume_all(self.users, simulate=self.simulate)
        for job, user in resumed:
            self._send(user.id, f"🔄 봇이 다시 켜져서 이어서 두들기는 중이야\n{job.title} · {_targets_text(job)}", silent=True)
        extra = f" (이어서 도는 작업 {len(resumed)}개)" if resumed else ""
        for admin in self.users.admins():
            self._send(admin.id, f"🤖 봇 켜졌어!{extra}", silent=True)
        self.log(f"🤖 봇 시작 · 사용자 {len(self.users.all())}명{extra}")

    def handle(self, update: dict) -> None:
        if "callback_query" in update:
            self._on_callback(update["callback_query"])
        elif "message" in update:
            self._on_message(update["message"])

    # ------------------------------------------------------------------ 보내기 도우미

    def _send(self, chat_id: int, text: str, *, buttons: list | None = None, keyboard: dict | None = None,
              silent: bool = False) -> dict:
        try:
            return self.api.send_message(chat_id, text, buttons=buttons, keyboard=keyboard, silent=silent) or {}
        except TelegramError as e:
            self.log(f"⚠️ 메시지 전송 실패 ({chat_id}): {e}")
            return {}

    def _safe_edit(self, chat_id: int, message_id: int | None, text: str, buttons: list | None = None) -> None:
        if not message_id:
            self._send(chat_id, text, buttons=buttons)
            return
        try:
            self.api.edit_message(chat_id, message_id, text, buttons=buttons)
        except TelegramError as e:
            self.log(f"⚠️ 메시지 수정 실패 ({chat_id}): {e}")

    @staticmethod
    def _cb(draft: Draft, action: str, arg: str = "") -> str:
        return f"nw:{draft.token}:{action}:{arg}"

    def _ask(self, user: BotUser, draft: Draft, text: str, rows: list) -> None:
        rows = list(rows) + [[("❌ 취소", self._cb(draft, "x"))]]
        draft.msg_id = self._send(user.id, text, buttons=rows).get("message_id")

    def _close_question(self, user: BotUser, draft: Draft, text: str) -> None:
        """질문 메시지의 버튼을 없애고 고른 답만 남긴다 (채팅이 깔끔하게)."""
        if draft.msg_id:
            self._safe_edit(user.id, draft.msg_id, text)
            draft.msg_id = None

    # ------------------------------------------------------------------ 메시지

    def _touch_user(self, sender: dict) -> BotUser:
        uid = int(sender["id"])
        name = " ".join(p for p in (sender.get("first_name"), sender.get("last_name")) if p) or "이름없음"
        username = sender.get("username") or ""
        user = self.users.get(uid)
        if user is None:
            user = BotUser(id=uid, name=name, username=username, created_at=_now_iso())
            self.users.put(user)
        elif (user.name, user.username) != (name, username):
            user.name, user.username = name, username
            self.users.put(user)
        return user

    def _on_message(self, msg: dict) -> None:
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        if chat.get("type") != "private" or not sender.get("id") or sender.get("is_bot"):
            return  # 단톡방에서는 아무것도 안 함 (비밀번호 같은 게 노출되면 안 되니까)
        user = self._touch_user(sender)
        if user.status == "blocked":
            return
        if not user.approved:
            self._request_approval(user)
            return

        text = (msg.get("text") or "").strip()
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        action = ACTIONS.get(command or text)
        draft = self.drafts.get(user.id)

        if draft and draft.kind == "login" and draft.step == "pw" and not action:
            self.api.delete_message(user.id, msg.get("message_id"))  # 비밀번호는 채팅에 남기지 않는다
            self._finish_login(user, draft, text)
            return

        if action == "cancel":
            had = self.drafts.pop(user.id, None)
            self._send(user.id, "취소했어" if had else "취소할 게 없어", keyboard=MAIN_KEYBOARD)
            return
        if action and (action not in ("help", "list") or (draft and draft.kind == "login")):
            self.drafts.pop(user.id, None)  # 다른 메뉴로 가면 입력 중이던 건 취소
        if action == "start":
            self._welcome(user)
        elif action == "help":
            self._send(user.id, HELP_TEXT, keyboard=MAIN_KEYBOARD)
        elif action == "new":
            self._start_new(user)
        elif action == "list":
            self._show_jobs(user)
        elif action == "account":
            self._show_account(user)
        elif action == "users" and user.is_admin:
            self._show_users(user)
        elif action == "jobs" and user.is_admin:
            self._show_all_jobs(user)
        elif draft and not command and not action:
            self._on_draft_text(user, draft, text)
        else:
            self._send(user.id, "아래 메뉴에서 골라줘 👇", keyboard=MAIN_KEYBOARD)

    def _request_approval(self, user: BotUser) -> None:
        if user.requested_at:
            self._send(user.id, "⏳ 아직 승인 대기 중이야. 승인되면 바로 알려줄게!")
            return
        admins = self.users.admins()
        if not admins:
            self._send(user.id, "아직 관리자가 설정 안 된 봇이야 🙏")
            return
        user.requested_at = _now_iso()
        self.users.put(user)
        for admin in admins:
            self._send(
                admin.id,
                f"🙋 새 사람이 봇을 쓰고 싶대!\n{user.display} · ID {user.id}",
                buttons=[[("✅ 승인", f"adm:ok:{user.id}"), ("🚫 거절", f"adm:no:{user.id}")]],
            )
        self.log(f"🙋 승인 요청: {user.display} ({user.id})")
        self._send(user.id, "👋 안녕! 이 봇은 승인된 사람만 쓸 수 있어.\n관리자한테 승인 요청 보냈으니까 조금만 기다려줘 ⏳")

    def _welcome(self, user: BotUser) -> None:
        lines = [f"👋 {user.name}, 반가워! 코레일 빈자리 매크로 봇이야 🚄", ""]
        if user.has_account:
            lines.append(f"코레일 계정: {mask(user.korail_id)} ✅")
            lines.append(f"{MENU_NEW} 누르면 매진 열차 빈자리 잡기 시작할 수 있어.")
        else:
            lines.append(f"먼저 {MENU_ACCOUNT} 눌러서 코레일 계정부터 등록해줘.")
        lines.append(f"\n자세한 건 {MENU_HELP}")
        self._send(user.id, "\n".join(lines), keyboard=MAIN_KEYBOARD)

    # ------------------------------------------------------------------ 계정

    def _show_account(self, user: BotUser) -> None:
        self.drafts.pop(user.id, None)
        if user.has_account:
            text = f"🔑 등록된 코레일 계정: {mask(user.korail_id)}" + (f" ({user.korail_name}님)" if user.korail_name else "")
            rows = [[("🔁 다시 등록", "acct:new"), ("🗑 계정 삭제", "acct:del")]]
        else:
            text = "🔑 아직 코레일 계정이 없어. 등록하자!"
            rows = [[("➕ 등록하기", "acct:new")]]
        if user.is_admin and self.cfg.has_account:
            rows.append([(f"💻 PC에 저장된 계정 쓰기 ({mask(self.cfg.korail_id)})", "acct:pc")])
        self._send(user.id, text, buttons=rows)

    def _start_login(self, user: BotUser) -> None:
        self.drafts[user.id] = Draft(kind="login", step="id")
        self._send(user.id, "코레일 아이디 보내줘 ✍️\n(회원번호 / 이메일 / 휴대폰번호 010-1234-5678)\n\n그만하려면 /cancel")

    def _login_lock_minutes(self, uid: int) -> int:
        now = time.monotonic()
        fails = [t for t in self.login_failures.get(uid, []) if now - t < LOGIN_LOCK_SECONDS]
        self.login_failures[uid] = fails
        if len(fails) < LOGIN_FAIL_LIMIT:
            return 0
        return int((LOGIN_LOCK_SECONDS - (now - fails[0])) // 60) + 1

    def _finish_login(self, user: BotUser, draft: Draft, password: str) -> None:
        self.drafts.pop(user.id, None)
        if not password:
            self._send(user.id, f"비밀번호가 비어 있어. {MENU_ACCOUNT}에서 다시 해줘", keyboard=MAIN_KEYBOARD)
            return
        locked = self._login_lock_minutes(user.id)
        if locked:
            self._send(user.id, f"🔐 로그인 실패가 많아서 잠깐 막아뒀어. {locked}분 뒤에 다시 해줘 (코레일 계정 잠김 방지)",
                       keyboard=MAIN_KEYBOARD)
            return
        self._send(user.id, "🔍 코레일 로그인 확인 중...")
        candidate = BotUser(id=user.id, korail_id=draft.login_id, korail_pw=password)
        try:
            name = self.make_client(candidate).login()
        except LoginError as e:
            self.login_failures.setdefault(user.id, []).append(time.monotonic())
            left = max(0, LOGIN_FAIL_LIMIT - len(self.login_failures[user.id]))
            self._send(
                user.id,
                f"❌ 로그인 실패: {e.message}\n⚠️ 코레일은 비밀번호 5번 틀리면 계정이 잠겨! 여기선 {left}번 더 해볼 수 있어",
                keyboard=MAIN_KEYBOARD,
            )
            return
        except KorailError as e:
            self._send(user.id, f"⚠️ 코레일 연결이 안 돼서 확인을 못 했어 ({e.message}). 잠시 뒤에 다시 해줘",
                       keyboard=MAIN_KEYBOARD)
            return
        user.korail_id, user.korail_pw, user.korail_name = candidate.korail_id, password, name or ""
        self.users.put(user)
        self.login_failures.pop(user.id, None)
        self.log(f"🔑 코레일 계정 등록: {user.display}")
        self._send(user.id, f"✅ {name or '회원'}님 로그인 성공! 저장해뒀어.\n이제 {MENU_NEW} 눌러서 시작해봐", keyboard=MAIN_KEYBOARD)

    def _on_account_button(self, user: BotUser, action: str, cq: dict):
        if action == "new":
            self._start_login(user)
            return None
        if action == "del":
            self.jobs.stop_owner(str(user.id))
            user.korail_id = user.korail_pw = user.korail_name = ""
            self.users.put(user)
            self._edit_cq(cq, "🗑 코레일 계정 지웠어. (돌던 작업도 멈췄어)")
            return "지웠어"
        if action == "pc" and user.is_admin and self.cfg.has_account:
            user.korail_id, user.korail_pw = self.cfg.korail_id, self.cfg.korail_pw
            self.users.put(user)
            self._edit_cq(cq, f"💻 PC에 저장된 계정({mask(self.cfg.korail_id)})으로 설정했어")
            return "설정했어"
        return ("이 버튼은 못 써", True)

    # ------------------------------------------------------------------ 새 예매 (대화형)

    def _start_new(self, user: BotUser) -> None:
        if not user.has_account and not self.simulate:
            self._send(user.id, f"먼저 {MENU_ACCOUNT}에서 코레일 계정부터 등록해줘!", keyboard=MAIN_KEYBOARD)
            return
        limit = self.cfg.bot_max_jobs_per_user
        if self.jobs.count_active(owner=str(user.id)) >= limit:
            self._send(user.id, f"🙅 동시에 {limit}개까지만 돌릴 수 있어. {MENU_LIST}에서 하나 멈추고 다시 해줘")
            return
        draft = Draft(kind="new", step="dep")
        self.drafts[user.id] = draft
        self._ask(user, draft, "🚉 어디서 출발해?\n(버튼 누르거나 역 이름 입력)", self._station_rows(draft, "dep"))

    def _station_rows(self, draft: Draft, which: str, exclude: str = "") -> list:
        buttons = [(name, self._cb(draft, which, str(i))) for i, name in enumerate(BOT_STATIONS) if name != exclude]
        return [buttons[i : i + 3] for i in range(0, len(buttons), 3)]

    def _date_rows(self, draft: Draft) -> list:
        today = now_kst().date()
        buttons = []
        for offset in range(14):
            d = today + timedelta(days=offset)
            prefix = {0: "오늘 ", 1: "내일 "}.get(offset, "")
            buttons.append((f"{prefix}{d.month}/{d.day}({WEEKDAYS[d.weekday()]})", self._cb(draft, "date", d.strftime("%Y%m%d"))))
        return [buttons[i : i + 3] for i in range(0, len(buttons), 3)]

    def _time_rows(self, draft: Draft) -> list:
        is_today = draft.date == now_kst().strftime("%Y%m%d")
        first = ("⏱ 지금부터", self._cb(draft, "time", "now")) if is_today else ("🌅 첫차부터", self._cb(draft, "time", "0"))
        hours = list(range(5, 23))
        rows = [[first]]
        rows += [[(f"{h}시", self._cb(draft, "time", str(h))) for h in hours[i : i + 6]] for i in range(0, len(hours), 6)]
        return rows

    def _on_draft_text(self, user: BotUser, draft: Draft, text: str) -> None:
        if not text:
            self._send(user.id, "글자로 보내줘 🙏")
            return
        if draft.kind == "login":  # 아이디 입력 단계 (비밀번호는 _on_message 에서 따로 처리)
            draft.login_id = normalize_user_id(text)
            draft.step = "pw"
            self._send(
                user.id,
                "🔒 이제 비밀번호 보내줘. 보내자마자 채팅에서 바로 지워줄게.\n"
                "⚠️ 이 봇 운영자 컴퓨터에 저장되니까 믿을 수 있는 봇에서만 등록해줘",
            )
            return
        error = None
        try:
            if draft.step in ("dep", "arr"):
                error = self._set_station(user, draft, draft.step, normalize_station(text))
            elif draft.step == "date":
                self._set_date(user, draft, parse_date(text, now_kst().date()))
            elif draft.step == "time":
                self._set_time(user, draft, parse_time(text))
            elif draft.step == "people":
                self._set_people(user, draft, parse_passengers(text))
            else:
                self._send(user.id, "👆 위에 버튼으로 골라줘 (그만하려면 /cancel)")
                return
        except ValueError as e:
            error = str(e)
        if error:
            self._send(user.id, f"❌ {error}")

    def _on_draft_button(self, user: BotUser, rest: str, cq: dict):
        token, _, tail = rest.partition(":")
        action, _, arg = tail.partition(":")
        draft = self.drafts.get(user.id)
        if not draft or draft.kind != "new" or draft.token != token:
            return (f"지난 버튼이야. {MENU_NEW}로 다시 시작해줘", True)
        message_id = (cq.get("message") or {}).get("message_id")
        if action == "x":
            self.drafts.pop(user.id, None)
            self._safe_edit(user.id, message_id, "❌ 예매 만들기 취소했어")
            return "취소했어"
        expected = {
            "dep": "dep", "arr": "arr", "date": "date", "time": "time", "ppl": "people", "seat": "seat",
            "t": "pick", "more": "pick", "done": "pick", "spd": "speed", "go": "confirm",
        }
        if expected.get(action) != draft.step:
            return "지난 버튼이야"
        draft.msg_id = message_id
        try:
            if action in ("dep", "arr"):
                error = self._set_station(user, draft, action, BOT_STATIONS[int(arg)])
                return (error, True) if error else None
            if action == "date":
                parse_date(arg, now_kst().date())  # 그새 날짜가 지났으면 막기
                self._set_date(user, draft, arg)
            elif action == "time":
                self._set_time(user, draft, None if arg == "now" else f"{int(arg):02d}0000")
            elif action == "ppl":
                self._set_people(user, draft, Passengers(adult=int(arg)))
            elif action == "seat":
                self._set_seat(user, draft, SeatOption(arg))
            elif action == "t":
                return self._toggle_train(user, draft, int(arg))
            elif action == "more":
                return self._more_trains(user, draft)
            elif action == "done":
                return self._done_picking(user, draft)
            elif action == "spd":
                self._set_speed(user, draft, arg)
            elif action == "go":
                return self._launch(user, draft, notify_only=(arg == "notify"))
        except (ValueError, IndexError) as e:
            return (str(e) or "잘못된 버튼이야", True)
        return None

    def _set_station(self, user: BotUser, draft: Draft, which: str, name: str) -> str | None:
        if which == "arr" and name == draft.dep:
            return "출발역이랑 같은 역이야. 다른 역 골라줘"
        if which == "dep":
            draft.dep = name
            self._close_question(user, draft, f"🚉 출발: {name}")
            draft.step = "arr"
            self._ask(user, draft, "🏁 어디로 가?\n(버튼 누르거나 역 이름 입력)", self._station_rows(draft, "arr", exclude=name))
        else:
            draft.arr = name
            self._close_question(user, draft, f"🏁 도착: {name}")
            draft.step = "date"
            self._ask(user, draft, "📅 언제 가?\n(버튼 누르거나 1225, 12/25, +3 처럼 입력)", self._date_rows(draft))
        return None

    def _set_date(self, user: BotUser, draft: Draft, yyyymmdd: str) -> None:
        draft.date = yyyymmdd
        self._close_question(user, draft, f"📅 날짜: {fmt_date(yyyymmdd)}")
        draft.step = "time"
        self._ask(user, draft, "⏰ 몇 시 이후 열차 볼까?\n(버튼 누르거나 0830 처럼 입력)", self._time_rows(draft))

    def _set_time(self, user: BotUser, draft: Draft, hhmmss: str | None) -> None:
        if hhmmss is None:
            now = now_kst()
            hhmmss = now.strftime("%H%M00") if draft.date == now.strftime("%Y%m%d") else "000000"
        draft.time = hhmmss
        self._close_question(user, draft, f"⏰ {fmt_time(hhmmss)} 이후")
        draft.step = "people"
        rows = [[(f"어른 {n}", self._cb(draft, "ppl", str(n))) for n in (1, 2)],
                [(f"어른 {n}", self._cb(draft, "ppl", str(n))) for n in (3, 4)]]
        self._ask(user, draft, "👥 몇 명이야?\n어린이·경로가 있으면 '어른,어린이,경로' 숫자로 입력해줘 (예: 2,1,0)", rows)

    def _set_people(self, user: BotUser, draft: Draft, passengers: Passengers) -> None:
        passengers.validate()
        draft.passengers = passengers
        self._close_question(user, draft, f"👥 {passengers.describe()}")
        draft.step = "seat"
        self._ask(user, draft, "💺 좌석은?", [[(SEAT_SHORT[o], self._cb(draft, "seat", o.value))] for o in SeatOption])

    def _set_seat(self, user: BotUser, draft: Draft, seat: SeatOption) -> None:
        draft.seat = seat
        self._close_question(user, draft, f"💺 {SEAT_SHORT[seat]}")
        draft.step = "searching"
        msg = self._send(user.id, f"🔍 {draft.dep}→{draft.arr} {fmt_date(draft.date)} {fmt_time(draft.time)} 이후 열차 찾는 중...")
        message_id = msg.get("message_id")
        try:
            trains = search_trains(self.make_client(user), draft.dep, draft.arr, draft.date, draft.time,
                                   draft.passengers, TrainType.ALL)
        except LoginError as e:
            self.drafts.pop(user.id, None)
            self._safe_edit(user.id, message_id, f"❌ 코레일 로그인 실패: {e.message}\n{MENU_ACCOUNT}에서 다시 등록해줘")
            return
        except KorailError as e:
            self.drafts.pop(user.id, None)
            hints = []
            for name in (draft.dep, draft.arr):
                if name not in MAJOR_STATIONS and suggest_stations(name):
                    hints.append(f"혹시 '{name}' 말고 {', '.join(suggest_stations(name))}?")
            hint = ("\n" + "\n".join(hints)) if hints else ""
            self._safe_edit(user.id, message_id, f"❌ 조회 실패: {e.message}{hint}\n{MENU_NEW}로 다시 해줘")
            return
        trains = [t for t in trains if t.dep_date in ("", draft.date)]
        if not trains:
            self.drafts.pop(user.id, None)
            self._safe_edit(user.id, message_id, f"😶 그 시간 이후로 열차가 없어. {MENU_NEW}로 날짜·시간 바꿔서 다시 해줘")
            return
        draft.trains = trains[:MAX_PICK_TRAINS]
        draft.step = "pick"
        draft.msg_id = message_id
        self._render_picker(user, draft)

    def _render_picker(self, user: BotUser, draft: Draft) -> None:
        lines = [
            f"🚆 {draft.dep}→{draft.arr} {fmt_date(draft.date)} · {draft.passengers.describe()} · {SEAT_SHORT[draft.seat]}",
            f"노릴 열차를 눌러줘 (누른 순서 = 우선순위, 최대 {MAX_TARGETS}개)",
        ]
        if draft.picked:
            lines.append("✅ " + " → ".join(draft.trains[i].label for i in draft.picked))
        rows = []
        for i, tr in enumerate(draft.trains):
            mark = f"✅{draft.picked.index(i) + 1}" if i in draft.picked else "▫️"
            avail = "자리있음" if draft.seat.pick(tr) else "매진"
            rows.append([(f"{mark} {fmt_time(tr.dep_time)} {tr.label} · {avail}", self._cb(draft, "t", str(i)))])
        rows.append([("⏩ 더 늦은 열차", self._cb(draft, "more")), ("✔️ 다 골랐어", self._cb(draft, "done"))])
        rows.append([("❌ 취소", self._cb(draft, "x"))])
        self._safe_edit(user.id, draft.msg_id, "\n".join(lines), buttons=rows)

    def _toggle_train(self, user: BotUser, draft: Draft, index: int):
        if not 0 <= index < len(draft.trains):
            return None
        if index in draft.picked:
            draft.picked.remove(index)
            toast = "뺐어"
        else:
            if len(draft.picked) >= MAX_TARGETS:
                return (f"최대 {MAX_TARGETS}개까지만 돼", True)
            draft.picked.append(index)
            toast = f"{len(draft.picked)}순위로 넣었어"
        self._render_picker(user, draft)
        return toast

    def _more_trains(self, user: BotUser, draft: Draft):
        if len(draft.trains) >= MAX_PICK_TRAINS:
            return ("더는 못 불러와. 시간을 바꿔서 새로 해줘", True)
        last = max(t.dep_time for t in draft.trains)
        cursor = add_minutes(last, 1)
        if cursor <= last:
            return "더 늦은 열차가 없어"
        try:
            more = search_trains(self.make_client(user), draft.dep, draft.arr, draft.date, cursor, draft.passengers,
                                 TrainType.ALL)
        except KorailError as e:
            return (f"불러오기 실패: {e.message}", True)
        seen = {t.train_no for t in draft.trains}
        new = [t for t in more if t.train_no not in seen and t.dep_date in ("", draft.date)]
        if not new:
            return "더 늦은 열차가 없어"
        draft.trains.extend(new[: MAX_PICK_TRAINS - len(draft.trains)])
        self._render_picker(user, draft)
        return f"{len(new)}개 더 불러왔어"

    def _done_picking(self, user: BotUser, draft: Draft):
        if not draft.picked:
            return ("열차를 하나 이상 눌러줘", True)
        chosen = " → ".join(f"{fmt_time(draft.trains[i].dep_time)} {draft.trains[i].label}" for i in draft.picked)
        self._close_question(user, draft, f"🎯 노릴 열차: {chosen}")
        draft.step = "speed"
        order = [k for k in ("normal", "fast", "slow") if k in self.speeds]
        self._ask(user, draft, "⚡ 얼마나 자주 두들길까?", [[(SPEED_LABELS.get(k, k), self._cb(draft, "spd", k))] for k in order])
        return None

    def _set_speed(self, user: BotUser, draft: Draft, speed: str) -> None:
        if speed not in self.speeds:
            raise ValueError("없는 속도야")
        draft.speed = speed
        self._close_question(user, draft, f"⚡ {SPEED_LABELS.get(speed, speed)}")
        draft.step = "confirm"
        rows = [
            [("🚀 시작 (자리 나면 자동 예약)", self._cb(draft, "go", "auto"))],
            [("🔔 알림만 받기 (예약은 내가 직접)", self._cb(draft, "go", "notify"))],
        ]
        self._ask(user, draft, "📋 이대로 시작할까?\n\n" + self._build_job(user, draft).summary(), rows)

    def _build_job(self, user: BotUser, draft: Draft, notify_only: bool = False) -> Job:
        picked = [draft.trains[i] for i in draft.picked]
        return Job(
            id=self.store.new_id(),
            dep=draft.dep,
            arr=draft.arr,
            date=draft.date,
            targets=[Target(train_no=t.train_no, dep_time=t.dep_time, label=t.label) for t in picked],
            passengers=draft.passengers or Passengers(),
            seat=draft.seat or SeatOption.GENERAL_FIRST,
            train_type=TrainType.ALL,
            interval=tuple(self.speeds[draft.speed]),
            notify_only=notify_only,
            simulate=self.simulate,
            owner=str(user.id),
        )

    def _launch(self, user: BotUser, draft: Draft, notify_only: bool):
        self.drafts.pop(user.id, None)  # 두 번 눌러도 한 번만 시작되게
        if not user.has_account and not self.simulate:
            return (f"코레일 계정이 없어. {MENU_ACCOUNT}에서 등록해줘", True)
        per_user, total = self.cfg.bot_max_jobs_per_user, self.cfg.bot_max_jobs_total
        if self.jobs.count_active(owner=str(user.id)) >= per_user:
            self._safe_edit(user.id, draft.msg_id, f"🙅 동시에 {per_user}개까지만 돌릴 수 있어. {MENU_LIST}에서 하나 멈추고 다시 해줘")
            return None
        if self.jobs.count_active() >= total:
            self._safe_edit(user.id, draft.msg_id, f"🙅 지금 봇이 너무 바빠 (전체 {total}개 작업 중). 조금 있다가 다시 해줘")
            return None
        job = self._build_job(user, draft, notify_only)
        job.validate()
        self.store.save(job)
        self.jobs.start(job, user)
        self.log(f"🚀 {user.display}: {job.title} (작업 {job.id})")
        how = "빈자리 뜨면 바로 알려줄게" if notify_only else "매진이면 계속 두들기다가 잡히면 바로 여기로 알려줄게"
        self._safe_edit(user.id, draft.msg_id, f"🚀 시작했어! {how}.\n\n{job.summary()}\n\n진행상황은 {MENU_LIST}")
        return "시작!"

    # ------------------------------------------------------------------ 작업 목록

    def _job_status(self, job: Job) -> str:
        if self.jobs.is_active(job.id):
            return "running"
        status = self.store.read_state(job.id).get("status") or "idle"
        return "dead" if status in RUNNING_STATES else status

    def _render_jobs(self, jobs: list, view: str) -> tuple:
        lines = ["📋 예매 현황" if view == "mine" else "🛠 전체 작업"]
        rows = []
        for n, job in enumerate(jobs, 1):
            status = self._job_status(job)
            state = self.store.read_state(job.id)
            owner = ""
            if view == "all":
                who = self.users.get(int(job.owner)) if job.owner.isdigit() else None
                owner = f" · {who.name if who else job.owner}"
            lines += ["", f"{n}. {STATUS_LABELS.get(status, status)} · {job.title}{owner}", f"   🎯 {_targets_text(job)}"]
            detail = f"   시도 {int(state.get('attempts') or 0):,}회"
            message = str(state.get("message") or "").split("\n")[0]
            if message and status != "running":
                detail += f" · {message}"
            lines.append(detail)
            rsv = state.get("reservation") or {}
            if status == "reserved" and rsv.get("pay_deadline"):
                try:
                    deadline = datetime.fromisoformat(rsv["pay_deadline"]).strftime("%m/%d %H:%M")
                except ValueError:
                    deadline = rsv["pay_deadline"]
                lines.append(f"   ⏰ 결제기한 {deadline} · 예약번호 {rsv.get('rsv_id', '?')}")
            if status == "running":
                rows.append([(f"⏹ {n}번 멈추기", f"job:stop:{job.id}:{view}")])
            else:
                rows.append([(f"🗑 {n}번 지우기", f"job:rm:{job.id}:{view}")])
        rows.append([("🔄 새로고침", f"job:refresh::{view}")])
        return "\n".join(lines), rows

    def _show_jobs(self, user: BotUser, cq: dict | None = None) -> None:
        jobs = [j for j in self.store.list() if j.owner == str(user.id)][-8:][::-1]
        if jobs:
            text, rows = self._render_jobs(jobs, "mine")
        else:
            text, rows = f"아직 예매 작업이 없어. {MENU_NEW} 눌러서 시작해봐!", None
        if cq:
            self._edit_cq(cq, text, rows)
        else:
            self._send(user.id, text, buttons=rows)

    def _show_all_jobs(self, admin: BotUser, cq: dict | None = None) -> None:
        jobs = [j for j in self.store.list() if self._job_status(j) == "running"]
        if jobs:
            text, rows = self._render_jobs(jobs, "all")
        else:
            text, rows = "지금 도는 작업 없어", [[("🔄 새로고침", "job:refresh::all")]]
        if cq:
            self._edit_cq(cq, text, rows)
        else:
            self._send(admin.id, text, buttons=rows)

    def _on_job_button(self, user: BotUser, rest: str, cq: dict):
        action, _, tail = rest.partition(":")
        job_id, _, view = tail.partition(":")
        view = "all" if view == "all" and user.is_admin else "mine"
        refresh = (lambda: self._show_all_jobs(user, cq)) if view == "all" else (lambda: self._show_jobs(user, cq))
        if action == "refresh":
            refresh()
            return "새로고침했어"
        try:
            job = self.store.load(job_id)
        except JobNotFound:
            refresh()
            return "이미 없는 작업이야"
        if job.owner != str(user.id) and not user.is_admin:
            return ("남의 작업은 못 건드려", True)
        if action == "stop":
            done = self.jobs.stop(job.id)
            if not self.jobs.is_active(job.id) and self.store.read_state(job.id).get("status") in RUNNING_STATES + ("paused",):
                self.store.write_state(job.id, status="stopped", message="멈춤")
            if job.owner != str(user.id) and job.owner.isdigit():
                self._send(int(job.owner), f"⏹ 관리자가 작업을 멈췄어: {job.title}")
            toast = "멈췄어" if done else "멈추는 중이야"
        elif action == "rm":
            if self.jobs.is_active(job.id):
                return ("돌고 있는 건 먼저 멈춰줘", True)
            self.store.delete(job.id)
            toast = "지웠어"
        else:
            return None
        refresh()
        return toast

    # ------------------------------------------------------------------ 관리자

    def _show_users(self, admin: BotUser, cq: dict | None = None) -> None:
        others = [u for u in self.users.all() if not u.is_admin]
        if not others:
            text, rows = "아직 다른 사용자가 없어. 친구한테 봇 링크 보내줘!", None
        else:
            lines, rows = ["👥 사용자"], []
            for u in others:
                active = self.jobs.count_active(owner=str(u.id))
                lines.append(f"- {USER_STATUS.get(u.status, u.status)} {u.display} · 코레일 {'✅' if u.has_account else '❌'} · 작업 {active}개")
                if u.status == "approved":
                    rows.append([(f"🚫 {u.name} 차단", f"adm:block:{u.id}")])
                elif u.status == "blocked":
                    rows.append([(f"✅ {u.name} 다시 승인", f"adm:ok:{u.id}")])
                else:
                    rows.append([(f"✅ {u.name} 승인", f"adm:ok:{u.id}"), ("🚫 거절", f"adm:no:{u.id}")])
            text = "\n".join(lines)
        if cq:
            self._edit_cq(cq, text, rows)
        else:
            self._send(admin.id, text, buttons=rows)

    def _on_admin_button(self, admin: BotUser, rest: str, cq: dict):
        if not admin.is_admin:
            return ("관리자만 쓸 수 있어", True)
        action, _, arg = rest.partition(":")
        target = self.users.get(int(arg)) if arg.lstrip("-").isdigit() else None
        if not target or target.is_admin:
            return ("바꿀 수 없는 사용자야", True)
        if action == "ok":
            target.status = "approved"
            self.users.put(target)
            self._edit_cq(cq, f"✅ 승인했어: {target.display}")
            self._send(target.id, f"🎉 승인됐어! 먼저 {MENU_ACCOUNT}에서 코레일 계정 등록하고 {MENU_NEW} 눌러봐", keyboard=MAIN_KEYBOARD)
            self.log(f"✅ 승인: {target.display}")
            return "승인했어"
        if action in ("no", "block"):
            target.status = "blocked"
            self.users.put(target)
            self.drafts.pop(target.id, None)
            stopped = self.jobs.stop_owner(str(target.id))
            word = "거절" if action == "no" else "차단"
            self._edit_cq(cq, f"🚫 {word}했어: {target.display}" + (f" (작업 {stopped}개 멈춤)" if stopped else ""))
            self.log(f"🚫 {word}: {target.display}")
            return f"{word}했어"
        return None

    def _edit_cq(self, cq: dict, text: str, rows: list | None = None) -> None:
        message = cq.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id") or (cq.get("from") or {}).get("id")
        self._safe_edit(chat_id, message.get("message_id"), text, buttons=rows)

    # ------------------------------------------------------------------ 버튼 공통

    def _on_callback(self, cq: dict) -> None:
        sender = cq.get("from") or {}
        chat = (cq.get("message") or {}).get("chat") or {}
        user = self.users.get(int(sender.get("id", 0)))
        if chat.get("type") not in (None, "private") or not user or not user.approved:
            self.api.answer_callback(cq.get("id", ""), "권한이 없어", alert=True)
            return
        kind, _, rest = str(cq.get("data") or "").partition(":")
        handlers = {
            "adm": self._on_admin_button,
            "nw": self._on_draft_button,
            "job": self._on_job_button,
            "acct": self._on_account_button,
        }
        handler = handlers.get(kind)
        answer = handler(user, rest, cq) if handler else ("모르는 버튼이야", False)
        text, alert = (answer if isinstance(answer, tuple) else (answer, False))
        self.api.answer_callback(cq.get("id", ""), text, alert=alert)
