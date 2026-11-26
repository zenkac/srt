from __future__ import annotations

from datetime import datetime

from korail_macro.jobs import Job, Target
from korail_macro.korail import Passengers, Reservation, SeatOption, Train
from korail_macro.timeutil import KST

JOB_DATE = "20261225"
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=KST)


def make_train(no: str, dep_time: str, general: str = "13", special: str = "13", date: str = JOB_DATE) -> Train:
    return Train(
        train_type="00",
        train_type_name="KTX",
        train_group="100",
        train_no=no,
        dep_name="서울",
        dep_code="0001",
        dep_date=date,
        dep_time=dep_time,
        arr_name="부산",
        arr_code="0020",
        arr_date=date,
        arr_time="235900",
        run_date=date,
        general_seat=general,
        special_seat=special,
    )


def make_job(targets=None, **kw) -> Job:
    if targets is None:
        targets = [Target("00101", "080000", "KTX 101"), Target("00103", "083000", "KTX 103")]
    defaults = dict(
        id="abc123",
        dep="서울",
        arr="부산",
        date=JOB_DATE,
        targets=targets,
        passengers=Passengers(adult=1),
        seat=SeatOption.GENERAL_FIRST,
        interval=(1.0, 2.0),
    )
    defaults.update(kw)
    return Job(**defaults)


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps: list = []

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


class RecordingNotifier:
    def __init__(self):
        self.sent: list = []

    @property
    def notifiers(self):
        return [self]

    names = ["기록"]

    def send(self, title, message="", priority="default"):
        self.sent.append((title, message, priority))
        return True

    def titles(self):
        return [t for t, _, _ in self.sent]


class FakeClient:
    """search/reserve/login 결과를 순서대로 돌려주는 가짜 코레일."""

    def __init__(self, searches, reserves=None, logins=None):
        self.searches = list(searches)
        self.reserves = list(reserves or [])
        self.logins = list(logins or [])
        self.login_calls = 0
        self.search_calls: list = []
        self.reserve_calls: list = []
        self.existing: list = []

    def login(self):
        self.login_calls += 1
        if self.logins:
            effect = self.logins.pop(0)
            if isinstance(effect, Exception):
                raise effect
        return "홍길동"

    def search(self, dep, arr, date, time="000000", passengers=None, train_type="109"):
        self.search_calls.append(time)
        effect = self.searches.pop(0) if len(self.searches) > 1 else self.searches[0]
        if isinstance(effect, Exception):
            raise effect
        return [t for t in effect if t.dep_time >= time]

    def reserve(self, train, passengers, seat_option):
        self.reserve_calls.append(train.train_no)
        effect = self.reserves.pop(0) if self.reserves else None
        if isinstance(effect, Exception):
            raise effect
        if isinstance(effect, Reservation):
            return effect
        return Reservation(rsv_id="R1", train_label=train.label, dep_date=train.dep_date, seat_class=seat_option.pick(train))

    def reservations(self):
        return list(self.existing)
