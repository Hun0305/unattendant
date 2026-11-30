"""발행 정지 (docs/phase2.md 3.5). 켜져 있으면 publish_post와 add_english가 아무것도 올리지 않는다.

켜는 길은 둘이다. 어느 쪽이든 켜져 있으면 멈춘다.
- 정지 파일 logs/.publish-pause (JSON: 언제, 누가, 어디서, 사유). review pause·resume과 디스코드 /pause·/resume이
  쓰고 지운다. 봇은 logs/에 쓸 수 있으니 폰에서도 바로 된다
- 환경변수 BLOGOPS_PUBLISH_PAUSE=1 (프로세스 환경 또는 huninn.env). 파일이 지워져도 멈춰 있게 하고 싶을 때
Huninn의 툴로는 켜거나 끌 수 없다. 모드(승인·사후 거부·자동)와 상관없이 가장 먼저 본다.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from . import env, log
from .config import Config
from .fileio import write_atomic

PAUSE_FILE = ".publish-pause"
ENV_KEY = "BLOGOPS_PUBLISH_PAUSE"


class PausedError(Exception):
    pass


def path(config: Config) -> Path:
    return config.logs_dir / PAUSE_FILE


def _env_on(config: Config) -> bool:
    value = os.environ.get(ENV_KEY)
    if value is None:
        try:
            value = env.load(config).get(ENV_KEY)
        except (OSError, env.EnvError):
            value = None
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def state(config: Config) -> Optional[dict]:
    """멈춰 있으면 {at, by, via, reason, source}, 아니면 None. 파일이 깨져 있어도 멈춘 것으로 본다."""
    p = path(config)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError
        except (OSError, ValueError):
            data = {"reason": "정지 파일을 읽지 못했다"}
        return {**data, "source": "file"}
    if _env_on(config):
        return {"reason": f"{ENV_KEY}가 켜져 있다", "source": "env"}
    return None


def describe(s: dict) -> str:
    when = f" ({s['at']}, {s.get('via', '')})" if s.get("at") else ""
    return f"{s.get('reason') or '사유 없음'}{when}"


def check(config: Config) -> None:
    s = state(config)
    if s:
        raise PausedError(f"운영자가 발행을 멈춰 두었다: {describe(s)}. 발행하지 않는다. "
                          "다시 시도하지 말고 하루 요약에 적는다")


def pause(config: Config, reason: str, by: str = "operator", via: str = "cli") -> dict:
    if not (reason or "").strip():
        raise ValueError("멈추는 사유가 필요하다")
    record = {"at": config.now().isoformat(timespec="seconds"), "by": by, "via": via, "reason": reason.strip()}
    config.logs_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(path(config), json.dumps(record, ensure_ascii=False) + "\n")
    log.append(config, "publish_paused", by, via=via, reason=record["reason"])
    return record


def resume(config: Config, by: str = "operator", via: str = "cli") -> dict:
    """정지 파일을 지운다. 환경변수로 멈춘 것은 여기서 풀 수 없다(still_paused로 알린다)."""
    p = path(config)
    existed = p.exists()
    p.unlink(missing_ok=True)
    if existed:
        log.append(config, "publish_resumed", by, via=via)
    return {"removed": existed, "still_paused": state(config)}
