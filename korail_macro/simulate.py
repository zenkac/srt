"""연습 모드용 가짜 코레일 서버.

진짜 코레일에 접속하지 않고 '매진 → 매진 → ... → 빈자리 → 예약 성공' 흐름을 그대로 재현한다.
알림 설정이나 백그라운드 실행을 미리 확인해 볼 때 쓴다.
"""

from __future__ import annotations

import os
import random
from datetime import timedelta

from .korail import LoginError, Passengers, Reservation, SeatOption, SoldOutError, Train, TrainType
from .timeutil import now_kst


class SimulatedKorail:
    def __init__(self, sold_out_rounds: int | None = None, fail_login: bool = False):
        if sold_out_rounds is None:
            sold_out_rounds = int(os.environ.get("KORAIL_MACRO_SIM_ROUNDS", "8"))
        self.sold_out_rounds = sold_out_rounds
        self.fail_login = fail_login
        self.searches = 0
        self.name = "연습용"
        self._reservations: list = []

    def login(self) -> str:
        if self.fail_login:
            raise LoginError("비밀번호가 맞지 않습니다 (연습)")
        return self.name

    def search(self, dep, arr, date, time="000000", passengers=None, train_type=TrainType.ALL) -> list:
        self.searches += 1
        seats_open = self.searches > self.sold_out_rounds
        trains = []
        for i in range(36):  # 05:00 ~ 22:30, 30분 간격
            hh, mm = 5 + i // 2, 30 * (i % 2)
            dep_time = f"{hh:02d}{mm:02d}00"
            if dep_time < time:
                continue
            arr_h, arr_m = divmod(hh * 60 + mm + 160, 60)
            trains.append(
                Train(
                    train_type="00",
                    train_type_name="KTX",
                    train_group="100",
                    train_no=f"{101 + 2 * i:05d}",
                    dep_name=dep,
                    dep_code="0001",
                    dep_date=date,
                    dep_time=dep_time,
                    arr_name=arr,
                    arr_code="0020",
                    arr_date=date,
                    arr_time=f"{arr_h % 24:02d}{arr_m:02d}00",
                    run_date=date,
                    general_seat="11" if seats_open else "13",
                    special_seat="13",
                )
            )
            if len(trains) == 10:
                break
        return trains

    def reserve(self, train: Train, passengers: Passengers, seat_option: SeatOption) -> Reservation:
        seat_class = seat_option.pick(train)
        if seat_class is None:
            raise SoldOutError("잔여석이 없습니다 (연습)")
        rsv = Reservation(
            rsv_id=f"{random.randint(0, 10**10 - 1):010d}",
            train_label=train.label,
            dep_name=train.dep_name,
            arr_name=train.arr_name,
            dep_date=train.dep_date,
            dep_time=train.dep_time,
            arr_time=train.arr_time,
            seat_count=passengers.total,
            price=59800 * passengers.total,
            pay_deadline=now_kst() + timedelta(minutes=20),
            seat_class=seat_class,
        )
        self._reservations.append(rsv)
        return rsv

    def reservations(self) -> list:
        return list(self._reservations)

    def logout(self) -> None:
        pass
