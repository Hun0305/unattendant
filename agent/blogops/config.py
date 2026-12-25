"""경로와 한도. 값의 근거는 docs/blogops.md 1절."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")

# site/content/series/ 에 정의된 시리즈
SERIES = ("ops-log", "weekly-report", "pi-llm", "pi-vision")
# 지금 단계에서 쓸 수 있는 시리즈 (state/strategy.md). pi-llm은 2026-12-01에 열었다. pi-vision은 비전 실험이 준비되면 연다
CURRENT_SERIES = ("ops-log", "weekly-report", "pi-llm")


def find_tool(name: str) -> Optional[str]:
    # systemd 환경에는 ~/.local/bin이 PATH에 없을 수 있다
    found = shutil.which(name)
    if found:
        return found
    local = Path.home() / ".local" / "bin" / name
    return str(local) if local.exists() else None


@dataclass(frozen=True)
class Config:
    root: Path  # 운영 레포 체크아웃 (작업실 또는 매장)
    max_pending_approval: int = 1
    max_pending_veto: int = 2  # 사후 거부 창을 기다리는 초안. 승인 대기와 따로 센다 (docs/phase2.md 3.2)
    veto_window_hours: int = 12
    daily_publish_limit: int = 1
    max_tool_calls_per_cycle: int = 60
    max_quality_failures: int = 3
    ondemand_daily_limit: int = 5  # 반려·접기 직후 임시로 사이클을 돌리는 하루 상한 (docs/blogops.md 12절)
    body_min_chars: int = 1000  # 한국어 본문 (docs/blogops.md 6절)
    body_max_chars: int = 6000
    en_body_min_chars: int = 500  # 영어판 본문
    asset_max_bytes: int = 200_000  # 글에 넣는 그림 파일 하나의 최대 크기 (SD카드와 모바일 때문)
    site_root: Optional[Path] = None  # 사이트 레포 위치. 없으면 <root>/site
    preview_base_url: str = "https://preview.unattendant.dev"  # 승인 대기 초안의 미리보기 주소 (docs/blogops.md 11절)
    clock: Optional[Callable[[], datetime]] = None  # 테스트에서 시각을 고정할 때

    @classmethod
    def from_env(cls) -> "Config":
        # BLOGOPS_ROOT가 없으면 이 파일이 들어 있는 체크아웃을 쓴다 (agent/blogops/config.py → 루트)
        root = os.environ.get("BLOGOPS_ROOT") or Path(__file__).resolve().parents[2]
        site = os.environ.get("BLOGOPS_SITE_DIR")
        base = os.environ.get("BLOGOPS_PREVIEW_BASE_URL")
        extra = {"preview_base_url": base.rstrip("/")} if base else {}
        return cls(root=Path(root), site_root=Path(site) if site else None, **extra)

    def now(self) -> datetime:
        return self.clock() if self.clock else datetime.now(KST)

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def drafts_dir(self) -> Path:
        return self.state_dir / "drafts"

    @property
    def approvals_dir(self) -> Path:
        return self.state_dir / "approvals"

    @property
    def previews_dir(self) -> Path:
        return self.state_dir / "previews"  # 비공개. Caddy(:8081)가 서빙한다

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def cycle_request_path(self) -> Path:
        return self.logs_dir / ".cycle-request"  # 이 파일이 생기면 huninn-cycle-now.path가 사이클을 시작한다

    @property
    def site_dir(self) -> Path:
        return self.site_root or self.root / "site"

    @property
    def gitleaks_config(self) -> Path:
        return self.root / "ops" / "gitleaks.toml"
