"""매진이면 계속 두들기는 핵심 루프."""

from __future__ import annotations

import random
import sys
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional

from .jobs import Job
from .korail import (
    SEAT_CLASS_NAMES,
    KorailError,
    LoginError,
    NeedLoginError,
    NetworkError,
    Reservation,
    SoldOutError,
    Train,
)
from .notify import HIGH, LOW, URGENT
from .timeutil import add_minutes, now_kst, train_datetime


class Outcome(str, Enum):
    RESERVED = "reserved"  # 예약 성공
    FOUND = "found"  # (알림만 모드) 빈자리 발견
    EXPIRED = "expired"  # 노리던 열차가 다 출발함
    STOPPED = "stopped"  # 사용자가 멈춤
    FAILED = "failed"  # 로그인 실패 등으로 더 못 함


@dataclass
class Result:
    outcome: Outcome
    message: str
    attempts: int = 0
    reservation: Optional[Reservation] = None
    train: Optional[Train] = None


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


class Reporter:
    """진행 상황 출력.

    터미널이면 한 줄을 계속 덮어쓰고, 로그 파일(백그라운드)이면 tick_every 초마다 한 줄씩 남긴다.
    """

    def __init__(self, stream=None, interactive: bool | None = None, tick_every: float = 60.0):
        self.stream = stream or sys.stdout
        if interactive is None:
            interactive = bool(getattr(self.stream, "isatty", lambda: False)())
        self.interactive = interactive
        self.tick_every = tick_every
        self._last_tick = float("-inf")
        self._line_open = False
        self._spin = 0

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError):
            pass

    def event(self, message: str) -> None:
        prefix = "\n" if self._line_open else ""
        self._line_open = False
        self._write(f"{prefix}[{now_kst():%H:%M:%S}] {message}\n")

    def tick(self, message: str) -> None:
        if self.interactive:
            self._spin = (self._spin + 1) % len(SPINNER)
            self._write(f"\r{SPINNER[self._spin]} [{now_kst():%H:%M:%S}] {message}\x1b[K")
            self._line_open = True
        elif time.monotonic() - self._last_tick >= self.tick_every:
            self._last_tick = time.monotonic()
            self.event(message)

    def block(self, lines: list) -> None:
        """타임스탬프 없이 들여써서 여러 줄 출력."""
        self.close_line()
        self._write("".join(f"           {line}\n" for line in lines if line.strip()))

    def bell(self) -> None:
        if self.interactive:
            self._write("\a")

    def close_line(self) -> None:
        if self._line_open:
            self._write("\n")
            self._line_open = False


class MacroRunner:
    LOGIN_FAIL_LIMIT = 3  # 재로그인 실패 허용 횟수 (코레일은 5번 틀리면 계정 잠금)
    TRAIN_FAIL_LIMIT = 3  # 같은 열차가 이유 없이 계속 거절되면 목록에서 뺀다
    ERROR_NOTIFY_AFTER = 10  # 연속 오류가 이만큼 쌓이면 알림
    ERROR_NOTIFY_COOLDOWN = 30 * 60
    MAX_BACKOFF = 300.0
    HEARTBEAT_EVERY = 15.0
    PAGE_GAP = (0.3, 0.8)

    def __init__(
        self,
        job: Job,
        client,
        notifier,
        reporter: Reporter,
        *,
        should_stop: Callable[[], bool] = lambda: False,
        on_progress: Callable[[dict], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        now=now_kst,
        rng: random.Random | None = None,
        announce_start: bool = True,
        announce_stop: bool = True,
    ):
        self.job = job
        self.client = client
        self.notifier = notifier
        self.reporter = reporter
        self.should_stop = should_stop
        self.on_progress = on_progress or (lambda info: None)
        self._sleep_fn = sleep
        self._mono = monotonic
        self.now = now
        self.rng = rng or random.Random()
        self.announce_start = announce_start
        self.announce_stop = announce_stop  # False 면 '멈춤' 알림은 안 보냄 (봇은 직접 답장하니까)

        self.attempts = 0
        self.consecutive_errors = 0
        self.login_failures = 0
        self.relogin_streak = 0
        self.logged_in_once = False
        self.need_login = not job.notify_only  # 알림만 모드는 로그인 없이 조회부터 해 본다
        self.train_failures: dict = {}
        self.excluded: set = set()
        self._noted: set = set()
        self._known_rsv_ids: set = set()
        self._last_error_notify = float("-inf")
        self._last_heartbeat = float("-inf")
        self._status = "시작"

    # ------------------------------------------------------------------ 공개

    def run(self) -> Result:
        if self.announce_start:
            self.notifier.send("🚄 매크로 시작", self.job.summary(), LOW)
        try:
            result = self._loop()
        except KeyboardInterrupt:
            result = Result(Outcome.STOPPED, "Ctrl+C 로 멈췄어", self.attempts)
        self.reporter.close_line()
        self._announce(result)
        return result

    # ------------------------------------------------------------------ 루프

    def _loop(self) -> Result:
        job = self.job
        while True:
            if self.should_stop():
                return Result(Outcome.STOPPED, "멈춰 달라고 해서 멈췄어", self.attempts)

            active = self._active_targets()
            if not active:
                return Result(Outcome.EXPIRED, "노리던 열차가 다 출발했거나 제외돼서 끝냈어 ㅠ", self.attempts)

            if self.need_login:
                fatal = self._login()
                if fatal:
                    return fatal
                if self.need_login:
                    continue

            self.attempts += 1
            try:
                found = self._search(active)
            except NeedLoginError:
                self._session_expired()
                continue
            except KorailError as e:
                self._on_error(e, "조회")
                continue
            self.consecutive_errors = 0
            self.relogin_streak = 0

            available = [(t, tr) for t, tr in found if job.seat.pick(tr)]
            if not available:
                self._progress("전부 매진 · 계속 두들기는 중")
                self._wait_interval()
                continue

            for _target, train in available:
                result = self._try_reserve(train)
                if result:
                    return result
                if self.need_login:
                    break
            self._wait_interval()

    def _active_targets(self) -> list:
        now = self.now()
        active = []
        for t in self.job.targets:
            if t.train_no in self.excluded:
                continue
            if train_datetime(self.job.date, t.dep_time) <= now:
                self._note_once(f"departed:{t.train_no}", f"🚉 {t.describe()} 출발해버려서 목록에서 뺐어")
                continue
            active.append(t)
        return active

    def _search(self, active: list) -> list:
        """노리는 열차들의 최신 좌석 상태를 가져온다. [(Target, Train)] 우선순위 순."""
        job = self.job
        pending = sorted(active, key=lambda t: t.dep_time)
        found: dict = {}
        first = True
        while pending:
            if not first:
                self._sleep(self.rng.uniform(*self.PAGE_GAP))
            first = False
            # 조회 기준 시각은 1분 당겨서 해당 열차가 확실히 포함되게
            cursor = add_minutes(pending[0].dep_time, -1)
            trains = self.client.search(job.dep, job.arr, job.date, cursor, job.passengers, job.train_type)
            if not trains:
                break
            by_no = {tr.train_no: tr for tr in trains if tr.dep_date in ("", job.date)}
            last = max(tr.dep_time for tr in trains)
            remaining = []
            for t in pending:
                if t.train_no in by_no:
                    found[t.train_no] = by_no[t.train_no]
                elif t.dep_time > last:
                    remaining.append(t)
                else:
                    self._note_once(f"missing:{t.train_no}", f"🤔 {t.describe()} 이 조회 결과에 안 보여 (운행 변경?)")
            if len(remaining) == len(pending):
                break  # 더 진행이 안 되면 그만 (무한 루프 방지)
            pending = remaining
        return [(t, found[t.train_no]) for t in active if t.train_no in found]

    def _try_reserve(self, train: Train) -> Result | None:
        job = self.job
        seat_class = job.seat.pick(train)
        seat_name = SEAT_CLASS_NAMES.get(seat_class or "", "좌석")

        if job.notify_only:
            return Result(Outcome.FOUND, f"{train.describe()} {seat_name} 빈자리 떴어!", self.attempts, train=train)

        self.reporter.event(f"🎯 {train.label} {seat_name} 빈자리 발견! 바로 예약 시도")
        try:
            reservation = self.client.reserve(train, job.passengers, job.seat)
        except SoldOutError:
            self.reporter.event(f"😤 {train.label} 한 발 늦었어 (그새 나감). 계속 두들길게")
            return None
        except NeedLoginError:
            self._session_expired()
            return None
        except NetworkError as e:
            # 응답만 못 받고 실제론 예약됐을 수도 있으니 예약 목록을 확인한다
            existing = self._find_new_reservation(train)
            if existing:
                return Result(Outcome.RESERVED, "예약 성공!", self.attempts, reservation=existing, train=train)
            self.reporter.event(f"⚠️ 예약 요청 중 통신 오류: {e.message}")
            return None
        except KorailError as e:
            count = self.train_failures.get(train.train_no, 0) + 1
            self.train_failures[train.train_no] = count
            self.reporter.event(f"⚠️ {train.label} 예약 거절: {e.message} ({count}/{self.TRAIN_FAIL_LIMIT})")
            if count >= self.TRAIN_FAIL_LIMIT:
                self.excluded.add(train.train_no)
                msg = f"{train.label} 은(는) 계속 예약이 거절돼서 목록에서 뺐어.\n코레일 메시지: {e.message}"
                self.reporter.event("🚫 " + msg.replace("\n", " / "))
                self.notifier.send("⚠️ 열차 하나 제외했어", f"{job.title}\n{msg}", HIGH)
            return None
        return Result(Outcome.RESERVED, "예약 성공!", self.attempts, reservation=reservation, train=train)

    # ------------------------------------------------------------------ 로그인/오류

    def _login(self) -> Result | None:
        try:
            name = self.client.login()
        except LoginError as e:
            self.login_failures += 1
            if not self.logged_in_once or self.login_failures >= self.LOGIN_FAIL_LIMIT:
                return Result(
                    Outcome.FAILED,
                    f"로그인 실패: {e.message}\n(비밀번호 여러 번 틀리면 코레일 계정이 잠겨서 바로 멈췄어. 설정 확인해줘)",
                    self.attempts,
                )
            self.reporter.event(f"⚠️ 재로그인 실패 ({self.login_failures}/{self.LOGIN_FAIL_LIMIT}): {e.message} → 1분 쉬고 다시")
            self._sleep(60)
            return None
        except KorailError as e:
            self._on_error(e, "로그인")
            return None

        self.need_login = False
        self.login_failures = 0
        if self.logged_in_once:
            self.reporter.event("🔑 세션 만료돼서 다시 로그인했어")
        else:
            self.logged_in_once = True
            self.reporter.event(f"🔑 로그인 OK{f' ({name}님)' if name else ''}")
            self._remember_existing_reservations()
        return None

    def _session_expired(self) -> None:
        self.need_login = True
        self.relogin_streak += 1
        if self.relogin_streak >= 3:
            # 로그인해도 바로 또 로그인하라고 하면 쉬지 않고 도는 걸 막는다
            self._on_error(KorailError("다시 로그인해도 계속 로그인이 필요하대"), "세션")

    def _remember_existing_reservations(self) -> None:
        try:
            self._known_rsv_ids = {r.rsv_id for r in self.client.reservations()}
        except KorailError:
            self._known_rsv_ids = set()

    def _find_new_reservation(self, train: Train) -> Reservation | None:
        try:
            for r in self.client.reservations():
                if r.rsv_id in self._known_rsv_ids:
                    continue
                same_train = r.raw.get("h_trn_no", train.train_no) == train.train_no
                if same_train and r.dep_date in ("", train.dep_date):
                    return r
        except KorailError:
            return None
        return None

    def _on_error(self, error: KorailError, context: str) -> None:
        self.consecutive_errors += 1
        delay = min(5.0 * 2 ** (self.consecutive_errors - 1), self.MAX_BACKOFF)
        self.reporter.event(
            f"⚠️ {context} 오류: {error.message} → {delay:.0f}초 쉬고 다시 (연속 {self.consecutive_errors}회)"
        )
        if any(word in error.message for word in ("버전", "업데이트")):
            self._note_once("version-hint", "💡 코레일 앱 버전이 바뀐 것 같아. README 의 '코레일이 막았을 때' 참고해줘")
        if (
            self.consecutive_errors >= self.ERROR_NOTIFY_AFTER
            and self._mono() - self._last_error_notify >= self.ERROR_NOTIFY_COOLDOWN
        ):
            self._last_error_notify = self._mono()
            self.notifier.send(
                "⚠️ 코레일 오류가 계속 나",
                f"{self.job.title}\n{error.message}\n(멈추진 않고 계속 시도 중이야)",
                HIGH,
            )
        self._progress(f"오류 나서 {delay:.0f}초 쉬는 중")
        self._sleep(delay)

    # ------------------------------------------------------------------ 알림/출력

    def _announce(self, result: Result) -> None:
        job = self.job
        if result.outcome is Outcome.RESERVED:
            details = result.reservation.describe() if result.reservation else (result.train.describe() if result.train else "")
            title = "🎉 예약 성공! 얼른 결제해!"
            body = (
                f"{details}\n\n💳 코레일톡 앱 → 승차권 예약/확인 에서 결제해줘.\n"
                f"결제기한 지나면 자동 취소돼! (시도 {result.attempts:,}회 만에 잡음)"
            )
            priority = URGENT
        elif result.outcome is Outcome.FOUND:
            title = "🔔 빈자리 떴어!"
            body = f"{result.message}\n얼른 코레일톡에서 잡아! (알림만 모드라 예약은 안 했어)"
            priority = URGENT
        elif result.outcome is Outcome.EXPIRED:
            title = "😢 매크로 종료"
            body = f"{job.title}\n{result.message} (시도 {result.attempts:,}회)"
            priority = HIGH
        elif result.outcome is Outcome.FAILED:
            title = "⛔ 매크로가 멈췄어"
            body = f"{job.title}\n{result.message}"
            priority = HIGH
        else:
            title = "⏹ 매크로 멈춤"
            body = f"{job.title}\n{result.message} (시도 {result.attempts:,}회)"
            priority = LOW

        self.reporter.event(title)
        self.reporter.block(body.splitlines())
        if result.outcome in (Outcome.RESERVED, Outcome.FOUND):
            self.reporter.bell()
        if result.outcome is Outcome.STOPPED and not self.announce_stop:
            return
        self.notifier.send(title, body, priority)

    def _progress(self, message: str) -> None:
        self._status = message
        self.reporter.tick(f"시도 {self.attempts:,}회 · {message}")
        self._heartbeat(force=True)

    def _heartbeat(self, force: bool = False) -> None:
        if force or self._mono() - self._last_heartbeat >= self.HEARTBEAT_EVERY:
            self._last_heartbeat = self._mono()
            self.on_progress({"attempts": self.attempts, "message": self._status})

    def _note_once(self, key: str, message: str) -> None:
        if key not in self._noted:
            self._noted.add(key)
            self.reporter.event(message)

    # ------------------------------------------------------------------ 대기

    def _wait_interval(self) -> None:
        lo, hi = self.job.interval
        self._sleep(self.rng.uniform(lo, hi))

    def _sleep(self, seconds: float) -> None:
        """멈춤 요청을 확인하면서 쪼개서 잔다."""
        end = self._mono() + seconds
        while True:
            left = end - self._mono()
            if left <= 0 or self.should_stop():
                return
            self._sleep_fn(min(left, 0.5))
            self._heartbeat()
