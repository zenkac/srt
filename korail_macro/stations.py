"""역 이름 정리 + 오타 났을 때 추천."""

from __future__ import annotations

import difflib

# 추천용 주요 역 목록 (검증용 아님: 여기 없는 역도 코레일이 받아주면 그대로 쓴다)
MAJOR_STATIONS = [
    "서울", "용산", "영등포", "광명", "수원", "평택", "천안아산", "천안", "오송", "조치원",
    "대전", "서대전", "김천구미", "구미", "동대구", "대구", "서대구", "경주", "포항", "울산(통도사)",
    "밀양", "구포", "부산", "창원", "창원중앙", "마산", "진주", "익산", "전주", "남원", "곡성",
    "구례구", "순천", "여천", "여수EXPO", "정읍", "광주송정", "광주", "나주", "목포", "계룡",
    "논산", "공주", "청량리", "상봉", "양평", "서원주", "원주", "만종", "횡성", "둔내", "평창",
    "강릉", "정동진", "동해", "제천", "단양", "영주", "안동", "행신",
]

ALIASES = {
    "울산": "울산(통도사)",
    "통도사": "울산(통도사)",
    "여수": "여수EXPO",
    "여수엑스포": "여수EXPO",
    "신경주": "경주",
}


def normalize_station(name: str) -> str:
    s = name.strip().replace(" ", "")
    if not s:
        raise ValueError("역 이름을 입력해줘")
    if s in ALIASES:
        return ALIASES[s]
    if s.endswith("역") and len(s) >= 3:  # 서울역 → 서울
        s = s[:-1]
    return ALIASES.get(s, s)


def suggest_stations(name: str, limit: int = 3) -> list:
    s = name.strip()
    prefix = [st for st in MAJOR_STATIONS if st.startswith(s) and st != s]
    close = difflib.get_close_matches(s, MAJOR_STATIONS, n=limit, cutoff=0.4)
    out = []
    for st in prefix + close:
        if st not in out and st != s:
            out.append(st)
    return out[:limit]
