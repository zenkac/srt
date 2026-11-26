"""텔레그램 봇을 가짜 텔레그램 + 가짜 코레일로 끝까지 돌려 본다."""

from __future__ import annotations

import itertools
import os
import stat
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from korail_macro.bot import BOT_STATIONS, MENU_ACCOUNT, MENU_LIST, MENU_NEW, KorailBot
from korail_macro.config import Config
from korail_macro.jobs import Job, Target
from korail_macro.korail import LoginError, Passengers, SeatOption, Throttle
from korail_macro.simulate import SimulatedKorail
from korail_macro.telegram import TelegramAPI, TelegramError
from korail_macro.timeutil import now_kst

FAST = {"normal": (0.01, 0.02), "fast": (0.01, 0.02), "slow": (0.01, 0.02)}
_ids = itertools.count(1)


class FakeAPI:
    """보낸 메시지/수정/삭제를 기록하는 가짜 텔레그램."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sent: list = []
        self.edits: list = []
        self.deleted: list = []
        self.answers: list = []
        self.markup: dict = {}  # (chat, message_id) -> 지금 달린 버튼
        self.order: list = []  # 버튼이 바뀐 순서
        self.commands = None
        self.updates: list = []
        self.timeline: list = []  # (chat_id, text) 보내기/수정 순서대로

    def send_message(self, chat_id, text, *, buttons=None, keyboard=None, silent=False):
        with self.lock:
            mid = next(_ids)
            self.sent.append(SimpleNamespace(chat_id=chat_id, text=text, buttons=buttons, keyboard=keyboard,
                                             silent=silent, message_id=mid))
            self.timeline.append((chat_id, text))
            self._set_markup(chat_id, mid, buttons)
        return {"message_id": mid, "chat": {"id": chat_id}}

    def edit_message(self, chat_id, message_id, text, *, buttons=None):
        with self.lock:
            self.edits.append(SimpleNamespace(chat_id=chat_id, message_id=message_id, text=text, buttons=buttons))
            self.timeline.append((chat_id, text))
            self._set_markup(chat_id, message_id, buttons)

    def _set_markup(self, chat_id, mid, buttons):
        self.markup[(chat_id, mid)] = buttons
        self.order.append((chat_id, mid))

    def answer_callback(self, callback_id, text=None, alert=False):
        self.answers.append((callback_id, text, alert))

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    def set_commands(self, commands):
        self.commands = commands

    def delete_webhook(self):
        pass

    def get_updates(self, offset=None, timeout=10):
        return self.updates.pop(0) if self.updates else []

    # ---- 테스트 도우미
    def texts(self, chat_id) -> list:
        with self.lock:
            return [text for who, text in self.timeline if who == chat_id]

    def all_text(self) -> str:
        with self.lock:
            return "\n".join(text for _, text in self.timeline)

    def button(self, chat_id, label, exact=False):
        with self.lock:
            seen = set()
            for key in reversed(self.order):
                if key in seen or key[0] != chat_id:
                    continue
                seen.add(key)
                for row in self.markup.get(key) or []:
                    for text, data in row:
                        if (text == label) if exact else (label in text):
                            return data, key[1]
        raise AssertionError(f"버튼 '{label}' 을(를) 못 찾음")


class Person:
    def __init__(self, bot, api, uid, name):
        self.bot, self.api, self.uid, self.name = bot, api, uid, name

    def _who(self):
        return {"id": self.uid, "first_name": self.name, "is_bot": False}

    def say(self, text, chat_type="private") -> int:
        mid = next(_ids)
        self.bot.handle({
            "update_id": next(_ids),
            "message": {"message_id": mid, "from": self._who(), "chat": {"id": self.uid, "type": chat_type}, "text": text},
        })
        return mid

    def press(self, label, exact=False):
        data, mid = self.api.button(self.uid, label, exact=exact)
        return self.press_data(data, mid)

    def press_data(self, data, mid=1):
        cq_id = f"cq{next(_ids)}"
        self.bot.handle({
            "update_id": next(_ids),
            "callback_query": {
                "id": cq_id,
                "from": self._who(),
                "message": {"message_id": mid, "chat": {"id": self.uid, "type": "private"}},
                "data": data,
            },
        })
        return next(a for a in reversed(self.api.answers) if a[0] == cq_id)

    def texts(self):
        return self.api.texts(self.uid)

    def last(self):
        return self.texts()[-1]


def wait_for(predicate, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def make_bot(tmp_path, **cfg_kw):
    api = FakeAPI()
    cfg = Config(bot_admin_id="1", telegram_token="123:abc", local_notify=False, **cfg_kw)
    bot = KorailBot(api, cfg, root=tmp_path / "bot", simulate=True, speeds=FAST)
    return bot, api


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "2")
    bot, api = make_bot(tmp_path)
    admin = Person(bot, api, 1, "형")
    friend = Person(bot, api, 2, "철수")
    yield SimpleNamespace(bot=bot, api=api, admin=admin, friend=friend, tmp=tmp_path)
    bot.jobs.shutdown(wait=5)


def approve(env, person):
    person.say("/start")
    env.admin.press("✅ 승인")
    assert env.bot.users.get(person.uid).approved


def register(person, user_id="cs@example.com", pw="pw1234!"):
    person.say(MENU_ACCOUNT)
    person.press("등록하기")
    person.say(user_id)
    return person.say(pw)


def book(person, *, trains=("08:30", "08:00"), go="🚀 시작"):
    person.say(MENU_NEW)
    person.press("서울", exact=True)
    person.press("부산", exact=True)
    person.press("내일")
    person.press("8시", exact=True)
    person.press("어른 2", exact=True)
    person.press("일반실 우선", exact=True)
    for t in trains:
        person.press(t)
    person.press("다 골랐어")
    person.press("보통")
    return person.press(go)


def jobs_of(bot, uid):
    return [j for j in bot.store.list() if j.owner == str(uid)]


# ------------------------------------------------------------------ 승인


def test_friend_needs_admin_approval(env):
    env.friend.say("/start")
    assert "승인 요청 보냈" in env.friend.last()
    assert any("쓰고 싶대" in t for t in env.api.texts(1))

    env.friend.say(MENU_NEW)
    assert "승인 대기 중" in env.friend.last()
    assert not jobs_of(env.bot, 2)

    env.admin.press("✅ 승인")
    assert env.bot.users.get(2).approved
    assert "승인됐어" in env.friend.last()


def test_stranger_buttons_and_group_messages_are_ignored(env):
    answer = Person(env.bot, env.api, 99, "모르는사람").press_data("job:stop:abc:mine")
    assert answer[1] == "권한이 없어" and answer[2] is True

    before = len(env.api.sent)
    env.friend.say("/start", chat_type="group")
    assert len(env.api.sent) == before


# ------------------------------------------------------------------ 계정


def test_password_is_deleted_and_stored_privately(env):
    approve(env, env.friend)
    pw_msg = register(env.friend, "01012345678", "supersecret!")

    assert (2, pw_msg) in env.api.deleted
    assert "supersecret!" not in env.api.all_text()
    assert "로그인 성공" in env.friend.last()
    user = env.bot.users.get(2)
    assert user.korail_id == "010-1234-5678" and user.korail_pw == "supersecret!"
    path = env.tmp / "bot" / "users.json"
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_menu_button_during_password_step_is_not_taken_as_password(env):
    approve(env, env.friend)
    env.friend.say(MENU_ACCOUNT)
    env.friend.press("등록하기")
    env.friend.say("cs@example.com")
    env.friend.say(MENU_LIST)  # 비번 대신 메뉴를 눌렀다
    assert not env.bot.users.get(2).has_account
    assert not env.api.deleted


def test_repeated_login_failures_are_locked(env, tmp_path):
    calls = {"n": 0}

    class WrongPassword(SimulatedKorail):
        def login(self):
            calls["n"] += 1
            raise LoginError("비밀번호가 틀렸습니다")

    env.bot.make_client = lambda user: WrongPassword()
    approve(env, env.friend)
    for _ in range(3):
        register(env.friend)
        assert "로그인 실패" in env.friend.last()
    register(env.friend)
    assert "잠깐 막아뒀어" in env.friend.last()
    assert calls["n"] == 3  # 네 번째는 코레일에 보내지도 않음


def test_admin_can_reuse_pc_account(tmp_path):
    bot, api = make_bot(tmp_path, korail_id="me@pc.com", korail_pw="pcpw")
    admin = Person(bot, api, 1, "형")
    admin.say(MENU_ACCOUNT)
    admin.press("PC에 저장된 계정")
    user = bot.users.get(1)
    assert (user.korail_id, user.korail_pw) == ("me@pc.com", "pcpw")


# ------------------------------------------------------------------ 예매


def test_booking_with_buttons_reserves_and_notifies_friend(env):
    approve(env, env.friend)
    register(env.friend)
    answer = book(env.friend)
    assert answer[1] == "시작!"

    (job,) = jobs_of(env.bot, 2)
    assert [t.dep_time for t in job.targets] == ["083000", "080000"]  # 누른 순서가 우선순위
    assert job.passengers.adult == 2 and job.seat is SeatOption.GENERAL_FIRST
    assert job.date == (now_kst().date() + timedelta(days=1)).strftime("%Y%m%d")

    assert wait_for(lambda: env.bot.store.read_state(job.id).get("status") == "reserved")
    success = [t for t in env.friend.texts() if t.startswith("🎉 예약 성공")]
    assert success and "08:30" in success[0] and "결제기한" in success[0]
    assert not any(t.startswith("🎉") for t in env.api.texts(1))  # 형한테는 안 감


def test_typed_answers_work(env):
    approve(env, env.friend)
    register(env.friend)
    env.friend.say(MENU_NEW)
    env.friend.say("서울역")
    env.friend.say("서울")
    assert "같은 역" in env.friend.last()
    env.friend.say("동대구")
    env.friend.say("+2")
    env.friend.say("0830")
    env.friend.say("2,1")
    draft = env.bot.drafts[2]
    assert (draft.dep, draft.arr, draft.time) == ("서울", "동대구", "083000")
    assert (draft.passengers.adult, draft.passengers.child) == (2, 1)
    assert draft.step == "seat"
    env.friend.say("아무말")
    assert "버튼으로 골라줘" in env.friend.last()


def test_old_buttons_are_rejected(env):
    approve(env, env.friend)
    register(env.friend)
    env.friend.say(MENU_NEW)
    data, mid = env.api.button(2, "서울", exact=True)
    env.friend.say("/cancel")
    answer = env.friend.press_data(data, mid)
    assert "지난 버튼" in answer[1] and answer[2] is True


def test_notify_only_job(env):
    approve(env, env.friend)
    register(env.friend)
    book(env.friend, go="알림만")
    (job,) = jobs_of(env.bot, 2)
    assert job.notify_only
    assert wait_for(lambda: env.bot.store.read_state(job.id).get("status") == "found")
    assert any(t.startswith("🔔 빈자리 떴어") for t in env.friend.texts())


def test_per_user_limit(env, monkeypatch):
    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "100000")
    env.bot.cfg.bot_max_jobs_per_user = 1
    approve(env, env.friend)
    register(env.friend)
    book(env.friend)
    env.friend.say(MENU_NEW)
    assert "1개까지만" in env.friend.last()


# ------------------------------------------------------------------ 목록 / 멈추기 / 권한


def test_list_stop_and_delete(env, monkeypatch):
    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "100000")
    approve(env, env.friend)
    register(env.friend)
    book(env.friend)
    (job,) = jobs_of(env.bot, 2)
    assert wait_for(lambda: int(env.bot.store.read_state(job.id).get("attempts") or 0) >= 1 or env.bot.jobs.is_active(job.id))

    env.friend.say(MENU_LIST)
    assert "두들기는 중" in env.friend.last()
    answer = env.friend.press("1번 멈추기")
    assert answer[1] in ("멈췄어", "멈추는 중이야")
    assert wait_for(lambda: not env.bot.jobs.is_active(job.id))
    assert env.bot.store.read_state(job.id)["status"] == "stopped"
    assert not any("매크로 멈춤" in t for t in env.friend.texts())  # 봇이 직접 답하니까 중복 알림 없음

    env.friend.press("1번 지우기")
    assert not jobs_of(env.bot, 2)


def test_cannot_touch_someone_elses_job(env, monkeypatch):
    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "100000")
    other = Person(env.bot, env.api, 3, "영희")
    approve(env, env.friend)
    approve(env, other)
    register(env.friend)
    book(env.friend)
    (job,) = jobs_of(env.bot, 2)
    answer = other.press_data(f"job:stop:{job.id}:mine")
    assert answer[1] == "남의 작업은 못 건드려"
    assert env.bot.jobs.is_active(job.id)


def test_admin_block_stops_jobs_and_ignores_user(env, monkeypatch):
    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "100000")
    approve(env, env.friend)
    register(env.friend)
    book(env.friend)
    (job,) = jobs_of(env.bot, 2)
    env.admin.say("/users")
    env.admin.press("철수 차단")
    assert wait_for(lambda: not env.bot.jobs.is_active(job.id))
    before = len(env.api.sent)
    env.friend.say(MENU_NEW)
    assert len(env.api.sent) == before


# ------------------------------------------------------------------ 재시작


def test_shutdown_pauses_and_restart_resumes(env, monkeypatch):
    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "100000")
    approve(env, env.friend)
    register(env.friend)
    book(env.friend)
    (job,) = jobs_of(env.bot, 2)
    env.bot.jobs.shutdown(wait=5)
    assert env.bot.store.read_state(job.id)["status"] == "paused"
    assert not any("멈춤" in t and t.startswith("⏹") for t in env.friend.texts())

    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "2")
    bot2 = KorailBot(env.api, env.bot.cfg, root=env.tmp / "bot", simulate=True, speeds=FAST)
    try:
        bot2._startup()
        assert any("이어서 두들기는 중" in t for t in env.friend.texts())
        assert wait_for(lambda: bot2.store.read_state(job.id).get("status") == "reserved")
    finally:
        bot2.jobs.shutdown(wait=5)


def test_crashed_job_state_is_resumed(tmp_path, monkeypatch):
    monkeypatch.setenv("KORAIL_MACRO_SIM_ROUNDS", "1")
    bot, api = make_bot(tmp_path)
    try:
        user = bot.users.get(1)
        tomorrow = (now_kst().date() + timedelta(days=1)).strftime("%Y%m%d")
        job = Job(id="crash1", dep="서울", arr="부산", date=tomorrow, targets=[Target("00113", "080000", "KTX 113")],
                  passengers=Passengers(), interval=FAST["normal"], simulate=True, owner=str(user.id))
        bot.store.save(job)
        bot.store.write_state(job.id, status="running", pid=999999)  # 봇이 갑자기 죽은 상황
        bot._startup()
        assert wait_for(lambda: bot.store.read_state(job.id).get("status") == "reserved")
        assert any(t.startswith("🎉 예약 성공") for t in api.texts(1))
    finally:
        bot.jobs.shutdown(wait=5)


# ------------------------------------------------------------------ 루프 / API / 스로틀


def test_run_forever_handles_updates_and_bad_token(env):
    env.api.updates = [[{"update_id": 41, "message": {"message_id": 5, "from": {"id": 2, "first_name": "철수"},
                                                     "chat": {"id": 2, "type": "private"}, "text": "/start"}}]]
    calls = {"n": 0}
    original = env.api.get_updates

    def get_updates(offset=None, timeout=10):
        calls["n"] += 1
        if calls["n"] == 2:
            assert offset == 42
            raise TelegramError("Unauthorized", 401)
        return original(offset, timeout)

    env.api.get_updates = get_updates
    env.bot.run_forever(poll_timeout=0)
    assert env.bot.offset == 42
    assert env.api.commands  # 명령어 메뉴 등록
    assert any("승인 요청" in t for t in env.friend.texts())


def test_telegram_api_retries_429_and_hides_token():
    responses = [
        {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 0}},
        {"ok": True, "result": {"message_id": 7}},
        {"ok": False, "error_code": 400, "description": "bad token 123:SECRET"},
    ]
    seen = []

    def transport(method, payload, timeout):
        seen.append((method, payload))
        return responses.pop(0)

    api = TelegramAPI("123:SECRET", transport=transport)
    assert api.send_message(5, "안녕", buttons=[[("버튼", "x")]])["message_id"] == 7
    assert seen[0][1]["reply_markup"] == {"inline_keyboard": [[{"text": "버튼", "callback_data": "x"}]]}
    with pytest.raises(TelegramError) as exc:
        api.get_me()
    assert "SECRET" not in str(exc.value)


def test_throttle_spaces_requests_across_threads():
    throttle = Throttle(0.05)
    start = time.monotonic()
    threads = [threading.Thread(target=throttle.wait) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert time.monotonic() - start >= 0.14


def test_station_buttons_fit_telegram_limits():
    for i, name in enumerate(BOT_STATIONS):
        assert len(f"nw:abcd:dep:{i}".encode()) <= 64
        assert name


def test_real_job_is_not_resumed_by_practice_bot(tmp_path):
    bot, api = make_bot(tmp_path)  # 연습 모드 봇
    try:
        tomorrow = (now_kst().date() + timedelta(days=1)).strftime("%Y%m%d")
        job = Job(id="real01", dep="서울", arr="부산", date=tomorrow, targets=[Target("00113", "080000", "KTX 113")],
                  passengers=Passengers(), simulate=False, owner="1")
        bot.store.save(job)
        bot.store.write_state(job.id, status="paused")
        bot._startup()
        assert not bot.jobs.is_active(job.id)
        assert bot.store.read_state(job.id)["status"] == "paused"
    finally:
        bot.jobs.shutdown(wait=5)
