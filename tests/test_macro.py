from __future__ import annotations

import random
from datetime import timedelta

from helpers import NOW, FakeClient, make_job, make_train
from korail_macro.jobs import Target
from korail_macro.korail import KorailError, LoginError, NeedLoginError, NetworkError, Reservation, SoldOutError
from korail_macro.macro import MacroRunner, Outcome

SOLD_OUT = [make_train("00101", "080000"), make_train("00103", "083000")]


def runner_for(job, client, notifier, reporter, clock, **kw):
    kw.setdefault("now", lambda: NOW)
    return MacroRunner(
        job,
        client,
        notifier,
        reporter,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        rng=random.Random(0),
        **kw,
    )


def with_seat(no="00103", dep="083000", general="11", special="13"):
    return [make_train("00101", "080000"), make_train(no, dep, general, special)] if no == "00103" else [
        make_train(no, dep, general, special),
        make_train("00103", "083000"),
    ]


def test_keeps_knocking_until_seat_then_reserves(notifier, reporter, clock):
    client = FakeClient([SOLD_OUT, SOLD_OUT, SOLD_OUT, with_seat()])
    result = runner_for(make_job(), client, notifier, reporter, clock).run()

    assert result.outcome is Outcome.RESERVED
    assert result.attempts == 4
    assert client.reserve_calls == ["00103"]
    assert client.login_calls == 1
    # 매번 1~2초 사이로 쉬었다
    waits = [s for s in clock.sleeps]
    assert waits and all(0 < s <= 2.0 for s in waits)
    assert notifier.titles()[0] == "🚄 매크로 시작"
    assert notifier.titles()[-1].startswith("🎉 예약 성공")
    assert notifier.sent[-1][2] == "urgent"


def test_respects_priority_order(notifier, reporter, clock):
    job = make_job(targets=[Target("00103", "083000", "KTX 103"), Target("00101", "080000", "KTX 101")])
    both = [make_train("00101", "080000", "11"), make_train("00103", "083000", "11")]
    client = FakeClient([both])
    result = runner_for(job, client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.RESERVED
    assert client.reserve_calls == ["00103"]  # 먼저 고른 열차부터


def test_snatched_seat_is_retried(notifier, reporter, clock):
    client = FakeClient([with_seat(), SOLD_OUT, with_seat()], reserves=[SoldOutError("잔여석 없음")])
    result = runner_for(make_job(), client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.RESERVED
    assert client.reserve_calls == ["00103", "00103"]


def test_session_expiry_triggers_relogin(notifier, reporter, clock):
    client = FakeClient([SOLD_OUT, NeedLoginError("로그인 필요", "P058"), with_seat()])
    result = runner_for(make_job(), client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.RESERVED
    assert client.login_calls == 2


def test_wrong_password_stops_immediately(notifier, reporter, clock):
    client = FakeClient([SOLD_OUT], logins=[LoginError("비밀번호 오류")])
    result = runner_for(make_job(), client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.FAILED
    assert client.login_calls == 1  # 계정 잠금 방지: 재시도 안 함
    assert client.search_calls == []
    assert notifier.titles()[-1].startswith("⛔")


def test_relogin_failures_are_capped(notifier, reporter, clock):
    client = FakeClient(
        [SOLD_OUT, NeedLoginError("x", "P058")],
        logins=[None, LoginError("a"), LoginError("b"), LoginError("c"), None],
    )
    result = runner_for(make_job(), client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.FAILED
    assert client.login_calls == 4  # 처음 1번 + 재로그인 실패 3번에서 멈춤


def test_network_errors_back_off_and_notify_once(notifier, reporter, clock):
    errors = [NetworkError("연결 실패")] * 12
    client = FakeClient([SOLD_OUT] + errors + [with_seat()])
    result = runner_for(make_job(), client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.RESERVED
    # 5, 10, 20, ... 최대 300초까지 점점 길게 쉰다
    total_backoff = sum(clock.sleeps)
    assert total_backoff > 5 + 10 + 20 + 40 + 80 + 160 + 300
    error_alerts = [t for t in notifier.titles() if "오류" in t]
    assert len(error_alerts) == 1


def test_departed_trains_are_dropped_and_job_expires(notifier, reporter, clock):
    later = NOW.replace(day=25, hour=9)  # 두 열차 다 출발한 뒤
    client = FakeClient([SOLD_OUT])
    result = runner_for(make_job(), client, notifier, reporter, clock, now=lambda: later).run()
    assert result.outcome is Outcome.EXPIRED
    assert client.search_calls == []


def test_departed_train_dropped_but_other_still_tried(notifier, reporter, clock):
    between = NOW.replace(day=25, hour=8, minute=10)  # 101(08:00)은 떠났고 103(08:30)은 남음
    client = FakeClient([[make_train("00103", "083000", "11")]])
    result = runner_for(make_job(), client, notifier, reporter, clock, now=lambda: between).run()
    assert result.outcome is Outcome.RESERVED
    assert client.reserve_calls == ["00103"]


def test_stop_request_ends_loop(notifier, reporter, clock):
    calls = {"n": 0}

    def should_stop():
        calls["n"] += 1
        return calls["n"] > 5

    client = FakeClient([SOLD_OUT])
    result = runner_for(make_job(), client, notifier, reporter, clock, should_stop=should_stop).run()
    assert result.outcome is Outcome.STOPPED
    assert client.reserve_calls == []


def test_notify_only_does_not_reserve_or_login(notifier, reporter, clock):
    client = FakeClient([SOLD_OUT, with_seat()])
    result = runner_for(make_job(notify_only=True), client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.FOUND
    assert client.reserve_calls == []
    assert client.login_calls == 0
    assert notifier.titles()[-1].startswith("🔔")


def test_train_rejected_repeatedly_is_excluded(notifier, reporter, clock):
    dup = KorailError("동일 시간대 예약이 있습니다", "WRR800029")
    job = make_job(targets=[Target("00103", "083000", "KTX 103")])
    client = FakeClient([[make_train("00103", "083000", "11")]], reserves=[dup, dup, dup])
    result = runner_for(job, client, notifier, reporter, clock).run()
    assert client.reserve_calls == ["00103"] * 3
    assert result.outcome is Outcome.EXPIRED  # 노릴 열차가 없어져서 종료
    assert any("제외" in t for t in notifier.titles())


def test_network_error_during_reserve_checks_if_it_actually_went_through(notifier, reporter, clock):
    client = FakeClient([SOLD_OUT, with_seat()], reserves=[NetworkError("timeout")])
    old = Reservation(rsv_id="OLD", raw={"h_trn_no": "00103"}, dep_date="20261225")
    new = Reservation(rsv_id="NEW", raw={"h_trn_no": "00103"}, dep_date="20261225")
    client.existing = [old]  # 매크로 시작 전부터 있던 예약은 무시해야 함

    original_reserve = client.reserve

    def reserve_then_appears(*a, **kw):
        client.existing = [old, new]
        return original_reserve(*a, **kw)

    client.reserve = reserve_then_appears
    result = runner_for(make_job(), client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.RESERVED
    assert result.reservation.rsv_id == "NEW"


def test_relogin_storm_is_slowed_down(notifier, reporter, clock):
    # 로그인은 되는데 조회할 때마다 로그인하라고 하는 이상한 상황
    client = FakeClient([NeedLoginError("x", "P058")] * 6 + [with_seat()])
    result = runner_for(make_job(), client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.RESERVED
    assert sum(clock.sleeps) >= 5  # 연속 재로그인에 백오프가 걸렸다


def test_multi_page_search_jumps_to_far_targets(notifier, reporter, clock):
    job = make_job(targets=[Target("00101", "080000", "KTX 101"), Target("00199", "200000", "KTX 199")])
    morning = [make_train(f"{101 + 2 * i:05d}", f"{8 + i // 2:02d}{30 * (i % 2):02d}00") for i in range(10)]
    evening = [make_train("00199", "200000", "11")]

    class PagedClient(FakeClient):
        def search(self, dep, arr, date, time="000000", passengers=None, train_type="109"):
            self.search_calls.append(time)
            return morning if time < "120000" else evening

    client = PagedClient([[]])
    result = runner_for(job, client, notifier, reporter, clock).run()
    assert result.outcome is Outcome.RESERVED
    assert client.reserve_calls == ["00199"]
    assert client.search_calls[:2] == ["075900", "195900"]  # 1분 당겨서 조회


def test_progress_is_reported(notifier, reporter, clock):
    seen = []
    client = FakeClient([SOLD_OUT, SOLD_OUT, with_seat()])
    runner_for(make_job(), client, notifier, reporter, clock, on_progress=seen.append).run()
    assert seen and seen[-1]["attempts"] >= 2
    assert "매진" in seen[-1]["message"]


def test_deadline_shown_in_success_notification(notifier, reporter, clock):
    rsv = Reservation(rsv_id="R9", train_label="KTX 103", pay_deadline=NOW + timedelta(minutes=20))
    client = FakeClient([with_seat()], reserves=[rsv])
    runner_for(make_job(), client, notifier, reporter, clock).run()
    assert "결제기한" in notifier.sent[-1][1]
