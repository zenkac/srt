"""사용자 입력 해석 (CLI 와 텔레그램 봇이 같이 씀)."""

from __future__ import annotations

import re

from .jobs import MAX_TARGETS
from .korail import Passengers


def mask(value: str) -> str:
    if not value:
        return ""
    if "@" in value:
        local, _, domain = value.partition("@")
        return f"{local[:2]}***@{domain}"
    if len(value) <= 4:
        return "*" * len(value)
    return f"{value[:3]}{'*' * (len(value) - 5)}{value[-2:]}"


def parse_passengers(text: str) -> Passengers:
    """'2' → 어른2 / '2,1' → 어른2 어린이1 / '2,1,1' → +경로1 / '어른2 경로1' 도 OK."""
    s = text.strip()
    if not s:
        return Passengers()
    named = re.findall(r"(어른|성인|어린이|아이|경로)\s*(\d+)", s)
    if named:
        p = Passengers(adult=0)
        for who, n in named:
            if who in ("어른", "성인"):
                p.adult += int(n)
            elif who in ("어린이", "아이"):
                p.child += int(n)
            else:
                p.senior += int(n)
    else:
        nums = re.split(r"[,\s/]+", s)
        if not all(n.isdigit() for n in nums) or len(nums) > 3:
            raise ValueError("예: 1 / 2,1 (어른2 어린이1) / 2,1,1 (+경로1)")
        counts = [int(n) for n in nums] + [0, 0]
        p = Passengers(adult=counts[0], child=counts[1], senior=counts[2])
    p.validate()
    return p


def parse_selection(text: str, count: int) -> list:
    """'3,1,5' / '2-4' / '1 3' → 0부터 시작하는 인덱스 목록 (입력 순서 = 우선순위)."""
    tokens = [t for t in re.split(r"[,\s]+", text.strip()) if t]
    if not tokens:
        raise ValueError("번호를 하나 이상 골라줘")
    picked: list = []
    for tok in tokens:
        m = re.fullmatch(r"(\d+)(?:[-~](\d+))?", tok)
        if not m:
            raise ValueError(f"'{tok}' 은(는) 번호가 아니야")
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        step = 1 if b >= a else -1
        for n in range(a, b + step, step):
            if not 1 <= n <= count:
                raise ValueError(f"{n}번은 목록에 없어 (1~{count})")
            if n - 1 not in picked:
                picked.append(n - 1)
    if len(picked) > MAX_TARGETS:
        raise ValueError(f"열차는 최대 {MAX_TARGETS}개까지만 골라줘")
    return picked
