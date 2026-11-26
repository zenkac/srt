from __future__ import annotations

import base64

import pytest
import requests

from helpers import make_train
from korail_macro.korail import (
    DEFAULT_KEY,
    KorailClient,
    KorailError,
    LoginError,
    NeedLoginError,
    NetworkError,
    Passengers,
    SeatOption,
    SoldOutError,
    classify_error,
    input_flag,
    normalize_user_id,
)

CPHD_KEY = "0123456789abcdef0123456789abcdef"  # 32 bytes → AES-256


class FakeResponse:
    def __init__(self, data=None, status=200, text=None):
        self._data = data
        self.status_code = status
        self.text = text if text is not None else ""

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class FakeSession:
    """엔드포인트 이름(URL 끝부분)별로 응답을 돌려주는 가짜 requests.Session."""

    def __init__(self, routes):
        self.routes = {k: list(v) if isinstance(v, list) else [v] for k, v in routes.items()}
        self.headers: dict = {}
        self.calls: list = []

    def _handle(self, method, url, payload):
        self.calls.append((method, url, payload))
        for suffix, responses in self.routes.items():
            if url.endswith(suffix):
                resp = responses.pop(0) if len(responses) > 1 else responses[0]
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise AssertionError(f"unexpected url {url}")

    def get(self, url, params=None, timeout=None):
        return self._handle("GET", url, params)

    def post(self, url, data=None, timeout=None):
        return self._handle("POST", url, data)

    def last(self, suffix):
        return [c for c in self.calls if c[1].endswith(suffix)][-1]


def cphd_ok():
    return FakeResponse({"strResult": "SUCC", "app.login.cphd": {"idx": "7", "key": CPHD_KEY}})


def login_ok():
    return FakeResponse(
        {"strResult": "SUCC", "strMbCrdNo": "1234567890", "Key": "SESSIONKEY", "strCustNm": "홍길동", "strEmailAdr": "a@b.c"}
    )


def decrypt(enc: str) -> str:
    aes = pytest.importorskip("Crypto.Cipher.AES")
    padding = pytest.importorskip("Crypto.Util.Padding")
    raw = base64.b64decode(base64.b64decode(enc))
    cipher = aes.new(CPHD_KEY.encode(), aes.MODE_CBC, CPHD_KEY[:16].encode())
    return padding.unpad(cipher.decrypt(raw), 16).decode()


# ------------------------------------------------------------------ 로그인


def test_login_encrypts_password_and_keeps_session_key():
    session = FakeSession({".common.code.do": cphd_ok(), ".login.Login": login_ok()})
    client = KorailClient("01012345678", "p@ss워드", session=session)

    assert client.login() == "홍길동"
    assert client.key == "SESSIONKEY"
    assert client.logged_in

    _, _, data = session.last(".login.Login")
    assert data["txtMemberNo"] == "010-1234-5678"  # 하이픈 자동으로 붙음
    assert data["txtInputFlg"] == "4"
    assert data["idx"] == "7"
    assert data["Device"] == "AD"
    assert data["txtPwd"] != "p@ss워드"
    assert decrypt(data["txtPwd"]) == "p@ss워드"


def test_login_failure_raises_login_error():
    fail = FakeResponse({"strResult": "FAIL", "h_msg_cd": "WRC000391", "h_msg_txt": "비밀번호 오류입니다."})
    session = FakeSession({".common.code.do": cphd_ok(), ".login.Login": fail})
    client = KorailClient("a@b.com", "wrong", session=session)
    with pytest.raises(LoginError) as exc:
        client.login()
    assert "비밀번호" in exc.value.message
    assert not client.logged_in
    assert client.key == DEFAULT_KEY


def test_login_without_cphd_key_is_retryable_error_not_login_error():
    session = FakeSession({".common.code.do": FakeResponse({"strResult": "FAIL", "h_msg_cd": "X"})})
    with pytest.raises(KorailError) as exc:
        KorailClient("a@b.com", "pw", session=session).login()
    assert not isinstance(exc.value, LoginError)


@pytest.mark.parametrize(
    "user_id,flag",
    [("someone@gmail.com", "5"), ("010-1234-5678", "4"), ("1234567890", "2")],
)
def test_input_flag(user_id, flag):
    assert input_flag(user_id) == flag


@pytest.mark.parametrize(
    "raw,expected",
    [("01012345678", "010-1234-5678"), ("010 123 4567", "010-123-4567"), ("a@b.com", "a@b.com"), ("123456", "123456")],
)
def test_normalize_user_id(raw, expected):
    assert normalize_user_id(raw) == expected


# ------------------------------------------------------------------ 조회


def search_payload():
    return {
        "strResult": "SUCC",
        "trn_infos": {
            "trn_info": [
                {
                    "h_trn_clsf_cd": "00",
                    "h_trn_clsf_nm": "KTX",
                    "h_trn_gp_cd": "100",
                    "h_trn_no": "00101",
                    "h_dpt_rs_stn_nm": "서울",
                    "h_dpt_rs_stn_cd": "0001",
                    "h_dpt_dt": "20261225",
                    "h_dpt_tm": "080000",
                    "h_arv_rs_stn_nm": "부산",
                    "h_arv_rs_stn_cd": "0020",
                    "h_arv_dt": "20261225",
                    "h_arv_tm": "103900",
                    "h_run_dt": "20261225",
                    "h_gen_rsv_cd": "13",
                    "h_spe_rsv_cd": "11",
                    "h_wait_rsv_flg": "9",
                    "h_rsv_psb_nm": "특실\n예약가능",
                },
                {
                    "h_trn_clsf_cd": "07",
                    "h_trn_clsf_nm": "KTX-산천",
                    "h_trn_gp_cd": "100",
                    "h_trn_no": "00103",
                    "h_dpt_dt": "20261225",
                    "h_dpt_tm": "083000",
                    "h_arv_tm": "110900",
                    "h_gen_rsv_cd": "13",
                    "h_spe_rsv_cd": "13",
                },
            ]
        },
    }


def test_search_parses_trains_and_sends_params():
    session = FakeSession({".seatMovie.ScheduleView": FakeResponse(search_payload())})
    client = KorailClient("a@b.com", "pw", session=session)
    trains = client.search("서울", "부산", "20261225", "075900", Passengers(adult=2, child=1))

    assert [t.train_no for t in trains] == ["00101", "00103"]  # 매진 열차도 포함
    first, second = trains
    assert first.label == "KTX 101" and second.label == "KTX-산천 103"
    assert not first.has_general_seat and first.has_special_seat and first.has_seat
    assert not second.has_seat
    assert first.status_text == "특실 예약가능"

    _, _, params = session.last(".seatMovie.ScheduleView")
    assert params["txtGoStart"] == "서울" and params["txtGoEnd"] == "부산"
    assert params["txtGoAbrdDt"] == "20261225" and params["txtGoHour"] == "075900"
    assert params["txtPsgFlg_1"] == "2" and params["txtPsgFlg_2"] == "1"


def test_search_no_results_returns_empty_list():
    fail = FakeResponse({"strResult": "FAIL", "h_msg_cd": "P100", "h_msg_txt": "조회 결과가 없습니다."})
    client = KorailClient("a@b.com", "pw", session=FakeSession({".seatMovie.ScheduleView": fail}))
    assert client.search("서울", "부산", "20261225") == []


@pytest.mark.parametrize(
    "response,exc",
    [
        (requests.ConnectionError("boom"), NetworkError),
        (requests.Timeout("slow"), NetworkError),
        (FakeResponse(None, status=200, text="<html>점검중</html>"), NetworkError),
        (FakeResponse({"x": 1}, status=503), NetworkError),
        (FakeResponse({"strResult": "FAIL", "h_msg_cd": "P058", "h_msg_txt": "로그인 후 사용하십시오"}), NeedLoginError),
        (FakeResponse({"strResult": "FAIL", "h_msg_cd": "ZZZ", "h_msg_txt": "알 수 없는 문제"}), KorailError),
    ],
)
def test_search_errors_are_classified(response, exc):
    client = KorailClient("a@b.com", "pw", session=FakeSession({".seatMovie.ScheduleView": response}))
    with pytest.raises(exc):
        client.search("서울", "부산", "20261225")


def test_classify_error():
    assert isinstance(classify_error("ERR211161", "x"), SoldOutError)
    assert isinstance(classify_error("NEW_CODE", "잔여석이 없습니다"), SoldOutError)
    assert isinstance(classify_error(None, "로그인이 필요합니다"), NeedLoginError)
    plain = classify_error("ABC", "동일한 시간대에 이미 예약이 있습니다")
    assert type(plain) is KorailError


# ------------------------------------------------------------------ 예약


def test_reserve_builds_request_and_fetches_deadline():
    reserve_ok = FakeResponse({"strResult": "SUCC", "h_pnr_no": "PNR42"})
    rsv_view = FakeResponse(
        {
            "strResult": "SUCC",
            "jrny_infos": {
                "jrny_info": [
                    {
                        "train_infos": {
                            "train_info": [
                                {
                                    "h_pnr_no": "PNR42",
                                    "h_trn_clsf_nm": "KTX",
                                    "h_trn_no": "00101",
                                    "h_dpt_rs_stn_nm": "서울",
                                    "h_arv_rs_stn_nm": "부산",
                                    "h_run_dt": "20261225",
                                    "h_dpt_tm": "080000",
                                    "h_arv_tm": "103900",
                                    "h_tot_seat_cnt": "003",
                                    "h_rsv_amt": "00179400",
                                    "h_ntisu_lmt_dt": "20261224",
                                    "h_ntisu_lmt_tm": "122000",
                                }
                            ]
                        }
                    }
                ]
            },
        }
    )
    session = FakeSession(
        {
            ".common.code.do": cphd_ok(),
            ".login.Login": login_ok(),
            ".certification.TicketReservation": reserve_ok,
            ".reservation.ReservationView": rsv_view,
        }
    )
    client = KorailClient("a@b.com", "pw", session=session)
    client.login()
    train = make_train("00101", "080000", general="13", special="11")
    rsv = client.reserve(train, Passengers(adult=1, child=1, senior=1), SeatOption.GENERAL_FIRST)

    _, _, params = session.last(".certification.TicketReservation")
    assert params["Key"] == "SESSIONKEY"
    assert params["txtTrnNo1"] == "00101" and params["txtDptTm1"] == "080000"
    assert params["txtPsrmClCd1"] == "2"  # 일반실 매진이라 특실로
    assert params["txtTotPsgCnt"] == "3"
    # 승객 그룹: 어른 / 어린이 / 경로(할인코드 131)
    assert (params["txtPsgTpCd1"], params["txtDiscKndCd1"], params["txtCompaCnt1"]) == ("1", "000", "1")
    assert (params["txtPsgTpCd2"], params["txtDiscKndCd2"]) == ("3", "000")
    assert (params["txtPsgTpCd3"], params["txtDiscKndCd3"]) == ("1", "131")

    assert rsv.rsv_id == "PNR42"
    assert rsv.price == 179400 and rsv.seat_count == 3
    assert rsv.seat_class == "2"
    assert rsv.pay_deadline is not None and rsv.pay_deadline.strftime("%m/%d %H:%M") == "12/24 12:20"
    assert "결제기한 12/24 12:20" in rsv.describe()


def test_reserve_still_succeeds_when_detail_lookup_fails():
    session = FakeSession(
        {
            ".certification.TicketReservation": FakeResponse({"strResult": "SUCC", "h_pnr_no": "PNR1"}),
            ".reservation.ReservationView": requests.Timeout("slow"),
        }
    )
    client = KorailClient("a@b.com", "pw", session=session)
    rsv = client.reserve(make_train("00101", "080000", general="11"), Passengers(), SeatOption.GENERAL_ONLY)
    assert rsv.rsv_id == "PNR1" and rsv.seat_class == "1" and rsv.train_label == "KTX 101"


def test_reserve_refuses_when_option_has_no_seat():
    client = KorailClient("a@b.com", "pw", session=FakeSession({}))
    with pytest.raises(SoldOutError):
        client.reserve(make_train("00101", "080000", general="13", special="11"), Passengers(), SeatOption.GENERAL_ONLY)


@pytest.mark.parametrize(
    "option,general,special,expected",
    [
        (SeatOption.GENERAL_FIRST, "11", "11", "1"),
        (SeatOption.GENERAL_FIRST, "13", "11", "2"),
        (SeatOption.GENERAL_ONLY, "13", "11", None),
        (SeatOption.SPECIAL_FIRST, "11", "13", "1"),
        (SeatOption.SPECIAL_FIRST, "11", "11", "2"),
        (SeatOption.SPECIAL_ONLY, "11", "13", None),
        (SeatOption.GENERAL_FIRST, "13", "00", None),
    ],
)
def test_seat_option_pick(option, general, special, expected):
    assert option.pick(make_train("1", "080000", general, special)) == expected


def test_passengers_validation():
    with pytest.raises(ValueError):
        Passengers(adult=0).validate()
    with pytest.raises(ValueError):
        Passengers(adult=10).validate()
    Passengers(adult=0, child=1).validate()
