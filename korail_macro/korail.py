"""코레일 모바일 앱 API(smart.letskorail.com) 클라이언트.

코레일톡 앱이 쓰는 JSON API 를 그대로 호출한다. 프로토콜 구조는 공개 라이브러리
korail2(carpedm20/korail2, BSD) 를 참고했고, 코드는 이 프로젝트용으로 새로 작성했다.

코레일이 앱/서버를 업데이트하면 여기 상수(버전, User-Agent)가 바뀌어야 할 수 있다.
그래서 버전/UA 는 설정 파일(config.json)에서 덮어쓸 수 있게 해 뒀다.
"""

from __future__ import annotations

import base64
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum

import requests

from .aes import cbc_encrypt
from .timeutil import KST, fmt_date, fmt_time

BASE_URL = "https://smart.letskorail.com:443/classes/com.korail.mobile"
ENDPOINTS = {
    "code": ".common.code.do",
    "login": ".login.Login",
    "logout": ".common.logout",
    "search": ".seatMovie.ScheduleView",
    "reserve": ".certification.TicketReservation",
    "reservations": ".reservation.ReservationView",
}

DEVICE = "AD"  # 안드로이드
DEFAULT_VERSION = "231231001"
DEFAULT_USER_AGENT = "Dalvik/2.1.0 (Linux; U; Android 14; SM-S912N Build/UP1A.231005.007)"
DEFAULT_KEY = "korail1234567890"  # 로그인 전 기본 Key (로그인하면 서버가 새 Key 를 준다)

EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
PHONE_RE = re.compile(r"\d{3}-\d{3,4}-\d{4}")


class TrainType:
    ALL = "109"
    KTX = "100"


TRAIN_TYPE_LABELS = {TrainType.ALL: "전체", TrainType.KTX: "KTX만"}


# --------------------------------------------------------------------------- 오류


class KorailError(Exception):
    """코레일 서버가 FAIL 을 돌려준 경우 등 일반 오류."""

    def __init__(self, message: str, code: str | None = None):
        super().__init__(f"{message} [{code}]" if code else message)
        self.message = message
        self.code = code


class NetworkError(KorailError):
    """통신 실패/타임아웃/이상한 응답. 잠깐 쉬었다 다시 하면 되는 오류."""


class NeedLoginError(KorailError):
    """세션이 만료됨. 다시 로그인하면 된다."""


class NoResultsError(KorailError):
    """조회 결과 없음."""


class SoldOutError(KorailError):
    """그 사이에 자리가 나갔음."""


class LoginError(KorailError):
    """아이디/비밀번호 등으로 로그인 거절.

    코레일은 비밀번호를 여러 번 틀리면 계정을 잠그기 때문에 이 오류는 함부로 재시도하면 안 된다.
    """


NEED_LOGIN_CODES = {"P058"}
NO_RESULT_CODES = {"P100", "WRG000000", "WRD000061", "WRT300005"}
SOLD_OUT_CODES = {"ERR211161"}
SOLD_OUT_WORDS = ("잔여석", "매진", "좌석이 부족", "좌석이 없")


def classify_error(code: str | None, message: str) -> KorailError:
    if code in NEED_LOGIN_CODES or "로그인" in message:
        return NeedLoginError(message, code)
    if code in NO_RESULT_CODES:
        return NoResultsError(message, code)
    if code in SOLD_OUT_CODES or any(w in message for w in SOLD_OUT_WORDS):
        return SoldOutError(message, code)
    return KorailError(message, code)


# --------------------------------------------------------------------------- 모델


def _clean_no(train_no: str) -> str:
    stripped = (train_no or "").lstrip("0")
    return stripped or (train_no or "?")


@dataclass(frozen=True)
class Train:
    train_type: str  # h_trn_clsf_cd  (00: KTX, 07: KTX-산천 ...)
    train_type_name: str  # h_trn_clsf_nm
    train_group: str  # h_trn_gp_cd
    train_no: str  # h_trn_no  (예: 00101)
    dep_name: str
    dep_code: str
    dep_date: str  # YYYYMMDD
    dep_time: str  # HHMMSS
    arr_name: str
    arr_code: str
    arr_date: str
    arr_time: str
    run_date: str
    general_seat: str = ""  # h_gen_rsv_cd  11: 예약가능 / 13: 매진 / 00: 없음
    special_seat: str = ""  # h_spe_rsv_cd
    wait_flag: str = ""  # h_wait_rsv_flg  9: 예약대기 가능
    status_text: str = ""  # h_rsv_psb_nm

    @classmethod
    def from_api(cls, d: dict) -> "Train":
        g = lambda k: str(d.get(k) or "").strip()  # noqa: E731
        return cls(
            train_type=g("h_trn_clsf_cd"),
            train_type_name=g("h_trn_clsf_nm") or "열차",
            train_group=g("h_trn_gp_cd"),
            train_no=g("h_trn_no"),
            dep_name=g("h_dpt_rs_stn_nm"),
            dep_code=g("h_dpt_rs_stn_cd"),
            dep_date=g("h_dpt_dt"),
            dep_time=g("h_dpt_tm"),
            arr_name=g("h_arv_rs_stn_nm"),
            arr_code=g("h_arv_rs_stn_cd"),
            arr_date=g("h_arv_dt"),
            arr_time=g("h_arv_tm"),
            run_date=g("h_run_dt"),
            general_seat=g("h_gen_rsv_cd"),
            special_seat=g("h_spe_rsv_cd"),
            wait_flag=g("h_wait_rsv_flg"),
            status_text=g("h_rsv_psb_nm").replace("\n", " "),
        )

    @property
    def has_general_seat(self) -> bool:
        return self.general_seat == "11"

    @property
    def has_special_seat(self) -> bool:
        return self.special_seat == "11"

    @property
    def has_seat(self) -> bool:
        return self.has_general_seat or self.has_special_seat

    @property
    def label(self) -> str:
        return f"{self.train_type_name} {_clean_no(self.train_no)}"

    def describe(self) -> str:
        return f"{self.label} {fmt_date(self.dep_date)} {fmt_time(self.dep_time)}→{fmt_time(self.arr_time)}"


def seat_status(code: str) -> str:
    return {"11": "가능", "13": "매진", "00": "-", "": "-"}.get(code, "매진")


@dataclass
class Passengers:
    adult: int = 1
    child: int = 0  # 만 6~12세
    senior: int = 0  # 만 65세 이상

    @property
    def total(self) -> int:
        return self.adult + self.child + self.senior

    def validate(self) -> None:
        if min(self.adult, self.child, self.senior) < 0:
            raise ValueError("인원은 0명 이상이어야 해")
        if not 1 <= self.total <= 9:
            raise ValueError("인원은 합쳐서 1~9명까지 돼")

    def describe(self) -> str:
        parts = [f"{name} {n}" for name, n in (("어른", self.adult), ("어린이", self.child), ("경로", self.senior)) if n]
        return ", ".join(parts) or "0명"

    def search_params(self) -> dict:
        return {
            "txtPsgFlg_1": str(self.adult),
            "txtPsgFlg_2": str(self.child),
            "txtPsgFlg_3": str(self.senior),
            "txtPsgFlg_4": "0",  # 중증 장애인
            "txtPsgFlg_5": "0",  # 경증 장애인
            "txtPsgFlg_8": "0",  # 유아
        }

    def reserve_params(self) -> dict:
        # (승객유형, 할인코드, 인원) — 어른/경로는 유형 1, 어린이는 3. 경로는 할인코드 131.
        groups = [("1", "000", self.adult), ("3", "000", self.child), ("1", "131", self.senior)]
        params: dict = {}
        idx = 0
        for typecode, discount, count in groups:
            if count <= 0:
                continue
            idx += 1
            params.update(
                {
                    f"txtPsgTpCd{idx}": typecode,
                    f"txtDiscKndCd{idx}": discount,
                    f"txtCompaCnt{idx}": str(count),
                    f"txtCardCode_{idx}": "",
                    f"txtCardNo_{idx}": "",
                    f"txtCardPw_{idx}": "",
                }
            )
        return params

    def to_dict(self) -> dict:
        return {"adult": self.adult, "child": self.child, "senior": self.senior}

    @classmethod
    def from_dict(cls, d: dict) -> "Passengers":
        return cls(adult=int(d.get("adult", 1)), child=int(d.get("child", 0)), senior=int(d.get("senior", 0)))


GENERAL, SPECIAL = "1", "2"  # txtPsrmClCd: 1 일반실, 2 특실
SEAT_CLASS_NAMES = {GENERAL: "일반실", SPECIAL: "특실"}


class SeatOption(str, Enum):
    GENERAL_FIRST = "general_first"
    GENERAL_ONLY = "general_only"
    SPECIAL_FIRST = "special_first"
    SPECIAL_ONLY = "special_only"

    @property
    def label(self) -> str:
        return {
            "general_first": "일반실 우선 (없으면 특실)",
            "general_only": "일반실만",
            "special_first": "특실 우선 (없으면 일반실)",
            "special_only": "특실만",
        }[self.value]

    def pick(self, train: Train) -> str | None:
        """이 열차에서 예약할 좌석 등급. 조건에 맞는 빈자리가 없으면 None."""
        g, s = train.has_general_seat, train.has_special_seat
        if self is SeatOption.GENERAL_ONLY:
            return GENERAL if g else None
        if self is SeatOption.SPECIAL_ONLY:
            return SPECIAL if s else None
        if self is SeatOption.GENERAL_FIRST:
            return GENERAL if g else (SPECIAL if s else None)
        return SPECIAL if s else (GENERAL if g else None)


@dataclass
class Reservation:
    rsv_id: str  # 예약번호 (h_pnr_no)
    train_label: str = ""
    dep_name: str = ""
    arr_name: str = ""
    dep_date: str = ""
    dep_time: str = ""
    arr_time: str = ""
    seat_count: int = 0
    price: int = 0
    pay_deadline: datetime | None = None
    seat_class: str = ""
    raw: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_api(cls, d: dict) -> "Reservation":
        g = lambda k: str(d.get(k) or "").strip()  # noqa: E731

        def to_int(v: str) -> int:
            try:
                return int(v)
            except ValueError:
                return 0

        deadline = None
        lmt_dt, lmt_tm = g("h_ntisu_lmt_dt"), g("h_ntisu_lmt_tm")
        if lmt_dt and lmt_tm:
            try:
                deadline = datetime.strptime(lmt_dt + lmt_tm[:6].ljust(6, "0"), "%Y%m%d%H%M%S").replace(tzinfo=KST)
            except ValueError:
                deadline = None
        return cls(
            rsv_id=g("h_pnr_no"),
            train_label=f"{g('h_trn_clsf_nm') or '열차'} {_clean_no(g('h_trn_no'))}",
            dep_name=g("h_dpt_rs_stn_nm"),
            arr_name=g("h_arv_rs_stn_nm"),
            dep_date=g("h_dpt_dt") or g("h_run_dt"),
            dep_time=g("h_dpt_tm"),
            arr_time=g("h_arv_tm"),
            seat_count=to_int(g("h_tot_seat_cnt")),
            price=to_int(g("h_rsv_amt")),
            pay_deadline=deadline,
            raw=dict(d),
        )

    @classmethod
    def minimal(cls, rsv_id: str, train: Train, seat_class: str, count: int) -> "Reservation":
        """예약 상세 조회가 실패했을 때 우리가 아는 정보로만 만든다."""
        return cls(
            rsv_id=rsv_id,
            train_label=train.label,
            dep_name=train.dep_name,
            arr_name=train.arr_name,
            dep_date=train.dep_date,
            dep_time=train.dep_time,
            arr_time=train.arr_time,
            seat_count=count,
            seat_class=seat_class,
        )

    def describe(self) -> str:
        lines = [f"{self.train_label} · {self.dep_name}→{self.arr_name}"]
        if self.dep_date and self.dep_time:
            when = f"{fmt_date(self.dep_date)} {fmt_time(self.dep_time)}"
            if self.arr_time:
                when += f"→{fmt_time(self.arr_time)}"
            lines.append(when)
        extra = []
        if self.seat_class:
            extra.append(SEAT_CLASS_NAMES.get(self.seat_class, self.seat_class))
        if self.seat_count:
            extra.append(f"{self.seat_count}석")
        if self.price:
            extra.append(f"{self.price:,}원")
        if extra:
            lines.append(" · ".join(extra))
        if self.rsv_id:
            lines.append(f"예약번호 {self.rsv_id}")
        if self.pay_deadline:
            lines.append(f"⏰ 결제기한 {self.pay_deadline:%m/%d %H:%M} 까지!")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "rsv_id": self.rsv_id,
            "train_label": self.train_label,
            "dep_name": self.dep_name,
            "arr_name": self.arr_name,
            "dep_date": self.dep_date,
            "dep_time": self.dep_time,
            "arr_time": self.arr_time,
            "seat_count": self.seat_count,
            "price": self.price,
            "pay_deadline": self.pay_deadline.isoformat() if self.pay_deadline else None,
            "seat_class": self.seat_class,
        }


# --------------------------------------------------------------------------- 클라이언트


class Throttle:
    """여러 작업이 한 컴퓨터(같은 IP)에서 코레일을 두드릴 때, 전체 요청 사이 최소 간격을 지킨다.

    텔레그램 봇으로 친구들 작업이 한꺼번에 돌 때 코레일한테 IP 차단당하지 않게 하려는 장치.
    """

    def __init__(self, min_gap: float):
        self.min_gap = max(0.0, float(min_gap))
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self.min_gap
        if delay > 0:
            time.sleep(delay)



def normalize_user_id(user_id: str) -> str:
    """휴대폰 번호는 코레일이 요구하는 010-1234-5678 형태로 맞춘다."""
    s = user_id.strip()
    digits = re.sub(r"[\s-]", "", s)
    if re.fullmatch(r"01\d{8,9}", digits):
        return f"{digits[:3]}-{digits[3:-4]}-{digits[-4:]}"
    return s


def input_flag(user_id: str) -> str:
    """로그인 아이디 종류: 2 회원번호 / 4 휴대폰 / 5 이메일."""
    if EMAIL_RE.fullmatch(user_id):
        return "5"
    if PHONE_RE.fullmatch(user_id):
        return "4"
    return "2"


def encrypt_password(password: str, key: str) -> str:
    """코레일 앱과 같은 방식: AES-CBC(key, iv=key[:16]) + PKCS7, 그리고 base64 두 번."""
    key_bytes = key.encode("utf-8")
    encrypted = cbc_encrypt(key_bytes, key_bytes[:16], password.encode("utf-8"))
    return base64.b64encode(base64.b64encode(encrypted)).decode("ascii")


class KorailClient:
    def __init__(
        self,
        user_id: str,
        password: str,
        *,
        version: str = DEFAULT_VERSION,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 10.0,
        session: requests.Session | None = None,
        throttle: Throttle | None = None,
    ):
        self.user_id = normalize_user_id(user_id)
        self._password = password
        self.version = version or DEFAULT_VERSION
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": user_agent or DEFAULT_USER_AGENT, "Accept-Encoding": "gzip"})
        self.key = DEFAULT_KEY
        self.logged_in = False
        self.name = ""
        self.membership_no = ""
        self.throttle = throttle

    # ---------------------------------------------------------------- 내부 호출

    def _call(self, method: str, name: str, params: dict) -> dict:
        url = BASE_URL + ENDPOINTS[name]
        if self.throttle:
            self.throttle.wait()
        try:
            if method == "GET":
                resp = self.session.get(url, params=params, timeout=self.timeout)
            else:
                resp = self.session.post(url, data=params, timeout=self.timeout)
        except requests.RequestException as e:
            raise NetworkError(f"코레일 서버 연결 실패 ({e.__class__.__name__})") from e
        if resp.status_code != 200:
            raise NetworkError(f"코레일 서버 응답 이상 (HTTP {resp.status_code})")
        try:
            data = resp.json()
        except ValueError as e:
            raise NetworkError("코레일 응답을 못 읽었어 (서버 점검 중일 수 있음)") from e
        if not isinstance(data, dict):
            raise NetworkError("코레일 응답 형식이 이상해")
        return data

    @staticmethod
    def _check(data: dict) -> dict:
        if data.get("strResult") == "FAIL":
            code = str(data.get("h_msg_cd") or "").strip() or None
            message = str(data.get("h_msg_txt") or "알 수 없는 오류").strip()
            raise classify_error(code, message)
        return data

    def _base(self, with_key: bool = False) -> dict:
        params = {"Device": DEVICE, "Version": self.version}
        if with_key:
            params["Key"] = self.key
        return params

    # ---------------------------------------------------------------- 로그인

    def login(self) -> str:
        """로그인하고 회원 이름을 돌려준다."""
        code = self._call("POST", "code", {"code": "app.login.cphd"})
        info = code.get("app.login.cphd") if code.get("strResult") == "SUCC" else None
        if not isinstance(info, dict) or not info.get("key"):
            raise KorailError("로그인용 암호화 키를 못 받았어", str(code.get("h_msg_cd") or "") or None)
        try:
            enc_pw = encrypt_password(self._password, str(info["key"]))
        except ValueError as e:  # 키 길이가 AES 규격이 아님 → 코레일 방식이 바뀐 것
            raise KorailError(f"비밀번호 암호화 실패 (코레일 로그인 방식이 바뀐 듯): {e}") from e

        data = self._call(
            "POST",
            "login",
            {
                **self._base(),
                "txtInputFlg": input_flag(self.user_id),
                "txtMemberNo": self.user_id,
                "txtPwd": enc_pw,
                "idx": info.get("idx", ""),
            },
        )
        if data.get("strResult") == "SUCC" and data.get("strMbCrdNo"):
            self.key = data.get("Key") or self.key
            self.name = str(data.get("strCustNm") or "")
            self.membership_no = str(data.get("strMbCrdNo"))
            self.logged_in = True
            return self.name
        self.logged_in = False
        message = str(data.get("h_msg_txt") or "로그인 실패").strip()
        raise LoginError(message, str(data.get("h_msg_cd") or "") or None)

    def logout(self) -> None:
        try:
            self.session.get(BASE_URL + ENDPOINTS["logout"], timeout=self.timeout)
        except requests.RequestException:
            pass
        self.logged_in = False

    # ---------------------------------------------------------------- 조회

    def search(
        self,
        dep: str,
        arr: str,
        date: str,
        time: str = "000000",
        passengers: Passengers | None = None,
        train_type: str = TrainType.ALL,
    ) -> list[Train]:
        """date(YYYYMMDD) time(HHMMSS) 이후 출발 열차 목록. 매진 열차도 포함해서 돌려준다."""
        passengers = passengers or Passengers()
        params = {
            **self._base(),
            "radJobId": "1",  # 직통
            "selGoTrain": train_type,
            "txtCardPsgCnt": "0",
            "txtGdNo": "",
            "txtGoAbrdDt": date,
            "txtGoEnd": arr,
            "txtGoHour": time,
            "txtGoStart": dep,
            "txtJobDv": "",
            "txtMenuId": "11",
            "txtSeatAttCd_2": "000",
            "txtSeatAttCd_3": "000",
            "txtSeatAttCd_4": "015",
            "txtTrnGpCd": train_type,
            **passengers.search_params(),
        }
        try:
            data = self._check(self._call("GET", "search", params))
        except NoResultsError:
            return []
        infos = (data.get("trn_infos") or {}).get("trn_info") or []
        if isinstance(infos, dict):
            infos = [infos]
        return [Train.from_api(i) for i in infos if isinstance(i, dict)]

    # ---------------------------------------------------------------- 예약

    def reserve(self, train: Train, passengers: Passengers, seat_option: SeatOption) -> Reservation:
        seat_class = seat_option.pick(train)
        if seat_class is None:
            raise SoldOutError("조건에 맞는 빈자리가 없어")
        params = {
            **self._base(with_key=True),
            "txtGdNo": "",
            "txtJobId": "1101",  # 1101 개인 예약 (1102 는 예약대기)
            "txtTotPsgCnt": str(passengers.total),
            "txtSeatAttCd1": "000",
            "txtSeatAttCd2": "000",
            "txtSeatAttCd3": "000",
            "txtSeatAttCd4": "015",
            "txtSeatAttCd5": "000",
            "hidFreeFlg": "N",
            "txtStndFlg": "N",
            "txtMenuId": "11",
            "txtSrcarCnt": "0",
            "txtJrnyCnt": "1",
            # 여정 1
            "txtJrnySqno1": "001",
            "txtJrnyTpCd1": "11",
            "txtDptDt1": train.dep_date,
            "txtDptRsStnCd1": train.dep_code,
            "txtDptTm1": train.dep_time,
            "txtArvRsStnCd1": train.arr_code,
            "txtTrnNo1": train.train_no,
            "txtRunDt1": train.run_date,
            "txtTrnClsfCd1": train.train_type,
            "txtPsrmClCd1": seat_class,
            "txtTrnGpCd1": train.train_group,
            "txtChgFlg1": "",
            # 여정 2 (편도라 비움)
            "txtJrnySqno2": "",
            "txtJrnyTpCd2": "",
            "txtDptDt2": "",
            "txtDptRsStnCd2": "",
            "txtDptTm2": "",
            "txtArvRsStnCd2": "",
            "txtTrnNo2": "",
            "txtRunDt2": "",
            "txtTrnClsfCd2": "",
            "txtPsrmClCd2": "",
            "txtChgFlg2": "",
            **passengers.reserve_params(),
        }
        data = self._check(self._call("GET", "reserve", params))
        rsv_id = str(data.get("h_pnr_no") or "").strip()

        detail = None
        if rsv_id:
            try:
                detail = next((r for r in self.reservations() if r.rsv_id == rsv_id), None)
            except KorailError:
                detail = None  # 예약은 이미 성공. 상세 조회 실패는 무시
        if detail is None:
            return Reservation.minimal(rsv_id, train, seat_class, passengers.total)
        return replace(detail, seat_class=seat_class)

    def reservations(self) -> list[Reservation]:
        """결제 전 예약 목록."""
        try:
            data = self._check(self._call("GET", "reservations", self._base(with_key=True)))
        except NoResultsError:
            return []
        result = []
        journeys = (data.get("jrny_infos") or {}).get("jrny_info") or []
        if isinstance(journeys, dict):
            journeys = [journeys]
        for jrny in journeys:
            trains = ((jrny or {}).get("train_infos") or {}).get("train_info") or []
            if isinstance(trains, dict):
                trains = [trains]
            result.extend(Reservation.from_api(t) for t in trains if isinstance(t, dict))
        return result


def search_trains(client, dep, arr, date, hhmmss, passengers, train_type=TrainType.ALL) -> list:
    """조회하다가 로그인이 필요하다고 하면 로그인하고 한 번 더."""
    try:
        return client.search(dep, arr, date, hhmmss, passengers, train_type)
    except NeedLoginError:
        client.login()
        return client.search(dep, arr, date, hhmmss, passengers, train_type)
