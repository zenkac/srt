"""예매 작업(Job) 정의와 저장소.

작업 하나 = "이 구간, 이 날짜, 이 열차들 중 하나 잡아줘".
~/.korail-macro/jobs/<id>.json        작업 정의
~/.korail-macro/jobs/<id>.state.json  실행 상태 (pid, 시도 횟수, 결과)
~/.korail-macro/logs/<id>.log         백그라운드 실행 로그
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from .config import app_dir, write_private
from .korail import TRAIN_TYPE_LABELS, Passengers, SeatOption, TrainType
from .timeutil import fmt_date, fmt_time, now_kst

# 두들기는 속도 프리셋 (초 단위 최소~최대, 그 사이 랜덤)
SPEEDS = {
    "fast": (1.0, 2.0),
    "normal": (3.0, 5.0),
    "slow": (10.0, 20.0),
}
SPEED_LABELS = {
    "fast": "빠르게 1~2초 (출발 임박/취소표 쏟아질 때)",
    "normal": "보통 3~5초 (추천)",
    "slow": "느긋하게 10~20초 (며칠씩 걸어둘 때)",
}
STATUS_LABELS = {
    "idle": "💤 대기",
    "starting": "⏳ 시작 중",
    "running": "🔄 두들기는 중",
    "reserved": "🎉 예약 성공",
    "found": "🔔 빈자리 알림 보냄",
    "expired": "😢 시간 지남",
    "stopped": "⏹  멈춤",
    "failed": "⛔ 실패",
    "dead": "💀 꺼져 있음",
    "paused": "⏸  잠깐 멈춤 (봇 꺼짐)",
}

MIN_INTERVAL = 1.0  # 이보다 빠르면 코레일한테 차단당하기 쉽다
MAX_TARGETS = 10


@dataclass
class Target:
    train_no: str  # 코레일 열차번호 (예: 00101)
    dep_time: str  # HHMMSS
    label: str  # 표시용 (예: KTX 101)

    def describe(self) -> str:
        return f"{self.label}({fmt_time(self.dep_time)})"


@dataclass
class Job:
    id: str
    dep: str
    arr: str
    date: str  # YYYYMMDD
    targets: list  # list[Target], 우선순위 순서
    passengers: Passengers = field(default_factory=Passengers)
    seat: SeatOption = SeatOption.GENERAL_FIRST
    train_type: str = TrainType.ALL
    interval: tuple = SPEEDS["normal"]
    notify_only: bool = False  # True 면 빈자리 알림만 하고 예약은 안 함
    simulate: bool = False  # True 면 가짜 코레일 서버로 연습
    created_at: str = ""
    owner: str = ""  # 텔레그램 봇 작업이면 주인의 텔레그램 ID

    def validate(self) -> None:
        if not self.targets:
            raise ValueError("노릴 열차를 최소 1개는 골라야 해")
        if len(self.targets) > MAX_TARGETS:
            raise ValueError(f"열차는 최대 {MAX_TARGETS}개까지만 노릴 수 있어")
        self.passengers.validate()
        lo, hi = self.interval
        if lo > hi:
            raise ValueError("간격 최소값이 최대값보다 커")
        if not self.simulate and lo < MIN_INTERVAL:
            raise ValueError(f"간격은 최소 {MIN_INTERVAL:g}초 이상이어야 해 (너무 빠르면 코레일한테 차단당해)")

    @property
    def title(self) -> str:
        return f"{self.dep}→{self.arr} {fmt_date(self.date)}"

    def summary(self) -> str:
        lines = [
            f"🚄 {self.dep} → {self.arr} · {fmt_date(self.date)} · {self.passengers.describe()}",
            f"💺 {self.seat.label}",
            "🎯 " + ", ".join(t.describe() for t in self.targets),
        ]
        if self.train_type != TrainType.ALL:
            lines.append(f"🚆 {TRAIN_TYPE_LABELS.get(self.train_type, self.train_type)}")
        if self.notify_only:
            lines.append("🔔 빈자리 나면 알림만 (예약 안 함)")
        if self.simulate:
            lines.append("🧪 연습 모드 (가짜 서버)")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "dep": self.dep,
            "arr": self.arr,
            "date": self.date,
            "targets": [{"train_no": t.train_no, "dep_time": t.dep_time, "label": t.label} for t in self.targets],
            "passengers": self.passengers.to_dict(),
            "seat": self.seat.value,
            "train_type": self.train_type,
            "interval": list(self.interval),
            "notify_only": self.notify_only,
            "simulate": self.simulate,
            "created_at": self.created_at,
            "owner": self.owner,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Job":
        return cls(
            id=d["id"],
            dep=d["dep"],
            arr=d["arr"],
            date=d["date"],
            targets=[Target(**t) for t in d.get("targets", [])],
            passengers=Passengers.from_dict(d.get("passengers", {})),
            seat=SeatOption(d.get("seat", SeatOption.GENERAL_FIRST.value)),
            train_type=d.get("train_type", TrainType.ALL),
            interval=tuple(d.get("interval", SPEEDS["normal"])),
            notify_only=bool(d.get("notify_only", False)),
            simulate=bool(d.get("simulate", False)),
            created_at=d.get("created_at", ""),
            owner=str(d.get("owner") or ""),
        )


class JobNotFound(Exception):
    pass


class JobStore:
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else app_dir()
        self.jobs_dir = self.root / "jobs"
        self.logs_dir = self.root / "logs"

    def _ensure(self) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def new_id() -> str:
        return secrets.token_hex(3)

    def job_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{job_id}.json"

    def state_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{job_id}.state.json"

    def stop_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{job_id}.stop"

    def log_path(self, job_id: str) -> Path:
        return self.logs_dir / f"{job_id}.log"

    def save(self, job: Job) -> None:
        self._ensure()
        if not job.created_at:
            job.created_at = now_kst().isoformat(timespec="seconds")
        write_private(self.job_path(job.id), json.dumps(job.to_dict(), ensure_ascii=False, indent=2))

    def resolve_id(self, job_id: str) -> str:
        """앞 몇 글자만 쳐도 찾아준다."""
        if self.job_path(job_id).exists():
            return job_id
        matches = [j.id for j in self.list() if j.id.startswith(job_id)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise JobNotFound(f"작업 '{job_id}' 을(를) 못 찾았어")
        raise JobNotFound(f"'{job_id}' 로 시작하는 작업이 여러 개야: {', '.join(matches)}")

    def load(self, job_id: str) -> Job:
        job_id = self.resolve_id(job_id)
        return Job.from_dict(json.loads(self.job_path(job_id).read_text(encoding="utf-8")))

    def list(self) -> list:
        if not self.jobs_dir.exists():
            return []
        jobs = []
        for p in self.jobs_dir.glob("*.json"):
            if p.name.endswith(".state.json"):
                continue
            try:
                jobs.append(Job.from_dict(json.loads(p.read_text(encoding="utf-8"))))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return sorted(jobs, key=lambda j: j.created_at)

    def read_state(self, job_id: str) -> dict:
        p = self.state_path(job_id)
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def write_state(self, job_id: str, **updates) -> dict:
        self._ensure()
        state = self.read_state(job_id)
        state.update(updates)
        state["updated_at"] = now_kst().isoformat(timespec="seconds")
        tmp = self.state_path(job_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path(job_id))
        return state

    def request_stop(self, job_id: str) -> None:
        self._ensure()
        self.stop_path(job_id).write_text("stop", encoding="utf-8")

    def stop_requested(self, job_id: str) -> bool:
        return self.stop_path(job_id).exists()

    def clear_stop(self, job_id: str) -> None:
        try:
            self.stop_path(job_id).unlink()
        except FileNotFoundError:
            pass

    def delete(self, job_id: str) -> None:
        for p in (self.job_path(job_id), self.state_path(job_id), self.stop_path(job_id), self.log_path(job_id)):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
