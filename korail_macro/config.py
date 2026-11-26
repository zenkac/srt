"""설정 파일(~/.korail-macro/config.json) 읽기/쓰기."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .korail import DEFAULT_USER_AGENT, DEFAULT_VERSION


def app_dir() -> Path:
    """데이터 폴더. KORAIL_MACRO_HOME 환경변수로 바꿀 수 있다."""
    custom = os.environ.get("KORAIL_MACRO_HOME")
    return Path(custom).expanduser() if custom else Path.home() / ".korail-macro"


@dataclass
class Config:
    korail_id: str = ""
    korail_pw: str = ""
    # 알림
    ntfy_topic: str = ""
    ntfy_server: str = "https://ntfy.sh"
    telegram_token: str = ""
    telegram_chat_id: str = ""
    local_notify: bool = True  # Termux / macOS / Linux 데스크톱 알림
    # 코레일 앱 흉내 (코레일이 업데이트하면 여기만 바꾸면 됨)
    api_version: str = DEFAULT_VERSION
    user_agent: str = DEFAULT_USER_AGENT
    # 텔레그램 봇 (친구들이랑 같이 쓰기). 봇 토큰은 위 telegram_token 을 같이 쓴다
    bot_admin_id: str = ""  # 관리자(형) 텔레그램 ID
    bot_max_jobs_per_user: int = 3
    bot_max_jobs_total: int = 10
    bot_min_gap: float = 0.3  # 모든 작업 합쳐서 코레일 요청 사이 최소 간격(초)

    @property
    def has_account(self) -> bool:
        return bool(self.korail_id and self.korail_pw)


def config_path() -> Path:
    return app_dir() / "config.json"


def load_config(apply_env: bool = True) -> Config:
    cfg = Config()
    path = config_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        known = {f.name for f in fields(Config)}
        for k, v in data.items():
            if k in known:
                setattr(cfg, k, v)
    if apply_env:
        # 환경변수가 있으면 우선 (설정 파일에 비번을 저장하기 싫을 때)
        cfg.korail_id = os.environ.get("KORAIL_ID") or cfg.korail_id
        cfg.korail_pw = os.environ.get("KORAIL_PW") or cfg.korail_pw
    return cfg


def save_config(cfg: Config) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private(path, json.dumps(asdict(cfg), ensure_ascii=False, indent=2))
    return path


def write_private(path: Path, text: str) -> None:
    """나만 읽을 수 있는 권한(600)으로 파일을 쓴다."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
