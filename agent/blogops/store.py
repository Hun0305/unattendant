"""초안과 승인 기록 (docs/blogops.md 3절).

state/drafts/<초안ID>/
    index.ko.md, index.en.md   Hugo 글 형식 (front matter + 본문)
    meta.json                  작성·수정 이력, 품질 검사 기록, 승인 요청 기록(디스코드 메시지 위치), 미리보기 토큰, 보류, 발행
state/approvals/<초안ID>.json  사람의 승인·반려 기록

초안의 상태는 따로 저장하지 않고, 지금 내용의 해시와 기록을 대조해 그때그때 계산한다.
승인은 승인할 때의 해시에 묶이므로, 승인 뒤 내용이 한 글자라도 바뀌면 자동으로 풀린다.
"""
from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import Callable, Optional

from . import frontmatter
from .config import SERIES, Config
from .fileio import read_json as _read_json
from .fileio import state_lock
from .fileio import write_atomic as _write_atomic
from .fileio import write_json as _write_json

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DRAFT_ID_RE = re.compile(r"^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$")
LANGS = ("ko", "en")
ASSET_SUFFIXES = (".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif")  # 초안에 둘 수 있는 그림
REASON_KINDS = ("content", "process")  # 반려가 글 때문인지 절차 때문인지. 절차는 자동 심사 일치율에서 뺀다
HISTORY_DIR = "history"  # 고치기 전 판 (review diff)

STATUS_LABELS = {
    "writing": "작성 중",
    "ready": "품질 통과",
    "awaiting_approval": "승인 대기",
    "approved": "승인됨",
    "rejected": "반려됨",
    "held": "보류",
    "published": "발행됨",
    "unpublished": "내림",  # 운영자가 발행한 글을 내렸다 (unpublish.py). 다시 발행되지 않는다
}


class StoreError(Exception):
    """잘못된 요청. 메시지는 사람과 Huninn이 그대로 읽는다."""


class Store:
    def __init__(self, config: Config, now: Optional[Callable] = None):
        self.config = config
        self._now = now or config.now

    def _ts(self) -> str:
        return self._now().isoformat(timespec="seconds")

    def _lock(self):
        return state_lock(self.config)

    # ── 경로 ──────────────────────────────────────────────

    def _dir(self, draft_id: str) -> Path:
        if not DRAFT_ID_RE.match(draft_id or ""):
            raise StoreError(f"초안 ID 형식이 아니다: {draft_id!r} (예: 20261008-naming)")
        path = self.config.drafts_dir / draft_id
        if not path.is_dir():
            raise StoreError(f"없는 초안이다: {draft_id}")
        return path

    def _approval_path(self, draft_id: str) -> Path:
        return self.config.approvals_dir / f"{draft_id}.json"

    def asset_paths(self, draft_id: str) -> list[Path]:
        """초안 폴더에 둔 그림 파일 (글 폴더로 같이 발행된다). 운영자가 state/drafts/<초안>/에 넣는다."""
        d = self._dir(draft_id)
        return sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in ASSET_SUFFIXES)

    def draft_paths(self, draft_id: str) -> dict[str, Path]:
        d = self._dir(draft_id)
        return {lang: d / f"index.{lang}.md" for lang in LANGS if (d / f"index.{lang}.md").exists()}

    # ── 읽기 ──────────────────────────────────────────────

    def meta(self, draft_id: str) -> dict:
        return _read_json(self._dir(draft_id) / "meta.json")

    def decisions(self, draft_id: str) -> list[dict]:
        self._dir(draft_id)
        return _read_json(self._approval_path(draft_id), {"decisions": []})["decisions"]

    def rejections(self, limit: int = 20) -> list[dict]:
        """모든 초안의 반려 기록(최근 것부터): 초안, 반려한 판의 제목, 사유, 시각.
        반려한 판이 남아 있지 않으면(이전 판 보관은 2026-10-27부터) 제목은 None이다. 지금 제목을 대신 쓰면 틀린 짝이 된다."""
        found = []
        for d in self.list_drafts():
            for dec in self.decisions(d["draft_id"]):
                if dec["decision"] != "rejected":
                    continue
                title = None
                text = self.version_text(d["draft_id"], dec["hash"], "ko")
                if text:
                    try:
                        title = frontmatter.parse(text)[0].get("title")
                    except ValueError:
                        pass
                found.append({"draft_id": d["draft_id"], "title": title, "reason": dec.get("reason") or "",
                              "at": dec["at"]})
        return sorted(found, key=lambda r: r["at"], reverse=True)[:limit]

    def content_hash(self, draft_id: str) -> str:
        # 글 파일(index.*.md)과 그림 파일을 이름 순으로, 파일 이름까지 포함해 이어 붙인 SHA-256
        h = hashlib.sha256()
        for path in sorted(self._dir(draft_id).glob("index.*.md")):
            h.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
        for path in self.asset_paths(draft_id):  # 그림이 없으면 아래는 돌지 않아 예전 해시와 같다
            h.update(b"asset:" + path.name.encode() + b"\0" + path.read_bytes() + b"\0")
        return h.hexdigest()

    def fields(self, draft_id: str, lang: str = "ko") -> tuple[dict, str]:
        path = self.draft_paths(draft_id).get(lang)
        if path is None:
            raise StoreError(f"{draft_id}에 {lang} 판이 없다")
        return frontmatter.parse(path.read_text(encoding="utf-8"))

    def status(self, draft_id: str) -> str:
        meta = self.meta(draft_id)
        if meta.get("unpublished"):
            return "unpublished"
        if meta.get("published"):
            return "published"
        if meta.get("held"):
            return "held"
        h = self.content_hash(draft_id)
        decisions = self.decisions(draft_id)
        if decisions and decisions[-1]["hash"] == h:
            return "approved" if decisions[-1]["decision"] == "approved" else "rejected"
        requests = meta.get("approval_requests", [])
        if requests and requests[-1]["hash"] == h:
            return "awaiting_approval"
        if self._passed_quality(meta, h):
            return "ready"
        return "writing"

    @staticmethod
    def _passed_quality(meta: dict, h: str) -> bool:
        quality = meta.get("quality", [])
        return bool(quality) and quality[-1]["hash"] == h and quality[-1]["passed"]

    def summary(self, draft_id: str) -> dict:
        meta = self.meta(draft_id)
        try:
            fields, _ = self.fields(draft_id, "ko")
        except (StoreError, ValueError) as e:
            # 파일 하나가 깨져도 목록 전체가 실패하지 않게 한다
            fields = {"title": f"(읽을 수 없음: {e})"}
        decisions = self.decisions(draft_id)
        request = self.approval_request(draft_id) or {}
        last_reject = next((d for d in reversed(decisions) if d["decision"] == "rejected"), None)
        return {
            "draft_id": draft_id,
            "status": self.status(draft_id),
            "title": fields.get("title"),
            "description": fields.get("description"),
            "series": meta.get("series"),
            "backlog_id": meta.get("backlog_id"),
            "langs": sorted(self.draft_paths(draft_id)),
            "hash": self.content_hash(draft_id),
            "created_at": meta["created_at"],
            "updated_at": meta["updated_at"],
            "last_quality": (meta.get("quality") or [None])[-1],
            "last_rejection": last_reject,
            "held": meta.get("held"),
            "published": meta.get("published"),
            # 지금 판의 승인 요청. mode가 veto이고 publish_after가 있으면 사후 거부 창이 열린 것이다
            "approval_mode": request.get("mode", "required") if request else None,
            "publish_after": request.get("publish_after"),
        }

    def read(self, draft_id: str) -> dict:
        """초안 하나의 언어별 제목·요약·태그·본문과 출처, 상태, 마지막 품질 검사와 반려 기록.
        반려된 초안을 고치려면 본문부터 읽어야 한다 (update_draft는 바꿀 항목만 받는다)."""
        s = self.summary(draft_id)
        langs, sources = {}, []
        for lang in s["langs"]:
            fields, body = self.fields(draft_id, lang)
            langs[lang] = {"title": fields.get("title"), "description": fields.get("description"),
                           "tags": fields.get("tags") or [], "body": body}
            sources = sources or fields.get("sources") or []
        return {"draft_id": draft_id, "status": s["status"], "series": s["series"], "backlog_id": s["backlog_id"],
                "langs": langs, "sources": sources, "figures": [p.name for p in self.asset_paths(draft_id)],
                "last_quality": s["last_quality"], "last_rejection": s["last_rejection"],
                "updated_at": s["updated_at"]}

    def list_drafts(self) -> list[dict]:
        if not self.config.drafts_dir.is_dir():
            return []
        ids = sorted(p.name for p in self.config.drafts_dir.iterdir() if p.is_dir() and DRAFT_ID_RE.match(p.name))
        return [self.summary(i) for i in ids]

    # ── 쓰기 (Huninn) ─────────────────────────────────────

    def create_draft(self, *, slug: str, series: str, ko: dict, en: Optional[dict] = None,
                     sources: Optional[list] = None, backlog_id: Optional[str] = None,
                     note: str = "초안 작성", model: Optional[str] = None) -> str:
        if not SLUG_RE.match(slug or "") or len(slug) > 60:
            raise StoreError(f"슬러그는 소문자·숫자·하이픈으로 60자 이내여야 한다: {slug!r}")
        if series not in SERIES:
            raise StoreError(f"없는 시리즈다: {series!r} (가능: {', '.join(SERIES)})")
        draft_id = f"{self._now():%Y%m%d}-{slug}"
        with self._lock():
            d = self.config.drafts_dir / draft_id
            if d.exists():
                raise StoreError(f"같은 ID의 초안이 이미 있다: {draft_id}")
            d.mkdir(parents=True)
            self._write_langs(d, series=series, ko=ko, en=en, sources=sources)
            ts = self._ts()
            _write_json(d / "meta.json", {
                "draft_id": draft_id,
                "slug": slug,
                "series": series,
                "backlog_id": backlog_id,
                "model": model,  # 초안을 쓴 모델 (cycle.py가 BLOGOPS_MODEL로 넘긴다. 손으로 만든 초안은 없음)
                "created_at": ts,
                "updated_at": ts,
                "revisions": [{"at": ts, "note": note, "hash": self.content_hash(draft_id)}],
                "quality": [],
                "approval_requests": [],
                "held": None,
                "published": None,
            })
        return draft_id

    def update_draft(self, draft_id: str, *, note: str, ko: Optional[dict] = None,
                     en: Optional[dict] = None, sources: Optional[list] = None) -> None:
        if not (note or "").strip():
            raise StoreError("무엇을 왜 고쳤는지(note)가 필요하다")
        with self._lock():
            d = self._dir(draft_id)
            meta = self.meta(draft_id)
            if meta.get("published"):
                raise StoreError("이미 발행된 초안은 고칠 수 없다")
            if meta.get("held"):
                raise StoreError("보류된 초안은 고칠 수 없다. 운영자의 판단이 필요하다")
            self._snapshot(d, self.content_hash(draft_id))
            merged = {}
            for lang, change in (("ko", ko), ("en", en)):
                current = None
                if (d / f"index.{lang}.md").exists():
                    fields, body = frontmatter.parse((d / f"index.{lang}.md").read_text(encoding="utf-8"))
                    current = {"title": fields.get("title"), "description": fields.get("description"),
                               "tags": fields.get("tags", []), "body": body}
                    if sources is None:
                        sources = fields.get("sources")
                merged[lang] = {**(current or {}), **(change or {})} if (current or change) else None
            self._write_langs(d, series=meta["series"], ko=merged["ko"], en=merged["en"], sources=sources)
            ts = self._ts()
            meta["updated_at"] = ts
            meta["revisions"].append({"at": ts, "note": note.strip(), "hash": self.content_hash(draft_id)})
            _write_json(d / "meta.json", meta)

    def _snapshot(self, d: Path, content_hash: str) -> None:
        # 고치기 전 판을 history/<해시12자>/에 남긴다. 운영자가 review diff로 반려한 판과 고친 판을 비교한다.
        # 하위 폴더라 해시(index.*.md)·그림 목록·발행 복사에는 들어가지 않는다
        dst = d / HISTORY_DIR / content_hash[:12]
        if dst.exists():
            return
        dst.mkdir(parents=True)
        for path in sorted(d.glob("index.*.md")):
            shutil.copy2(path, dst / path.name)

    def version_text(self, draft_id: str, content_hash: str, lang: str = "ko") -> Optional[str]:
        """해시가 가리키는 판의 글 파일. 지금 판이면 초안 파일, 이전 판이면 history/에 남은 것. 없으면 None."""
        d = self._dir(draft_id)
        if content_hash == self.content_hash(draft_id):
            path = d / f"index.{lang}.md"
        else:
            path = d / HISTORY_DIR / content_hash[:12] / f"index.{lang}.md"
        return path.read_text(encoding="utf-8") if path.exists() else None

    def _write_langs(self, d: Path, *, series: str, ko: Optional[dict], en: Optional[dict],
                     sources: Optional[list]) -> None:
        if not ko:
            raise StoreError("한국어판(ko)은 반드시 있어야 한다")
        for lang, part in (("ko", ko), ("en", en)):
            if part is None:
                continue
            missing = [k for k in ("title", "description", "body") if not str(part.get(k) or "").strip()]
            if missing:
                raise StoreError(f"{lang} 판에 빠진 항목: {', '.join(missing)}")
            fields = {"title": part["title"].strip(), "description": part["description"].strip(),
                      "series": [series], "tags": list(part.get("tags") or [])}
            if sources:
                fields["sources"] = sources
            _write_atomic(d / f"index.{lang}.md", frontmatter.render(fields, part["body"]))

    def record_quality(self, draft_id: str, passed: bool, problems: list[str]) -> dict:
        with self._lock():
            meta = self.meta(draft_id)
            record = {"at": self._ts(), "hash": self.content_hash(draft_id), "passed": passed, "problems": problems}
            meta["quality"].append(record)
            _write_json(self._dir(draft_id) / "meta.json", meta)
        return record

    def record_polish(self, draft_id: str, entry: dict) -> None:
        # 다듬기 시도와 결정 (polish.py). 내용(해시)은 바꾸지 않는다
        with self._lock():
            meta = self.meta(draft_id)
            meta.setdefault("polish", []).append(entry)
            _write_json(self._dir(draft_id) / "meta.json", meta)

    def record_ai_review(self, draft_id: str, entry: dict) -> None:
        # 자동 심사 결과 (ai_review.py). 내용(해시)과 상태는 바꾸지 않는다
        with self._lock():
            meta = self.meta(draft_id)
            meta.setdefault("ai_review", []).append(entry)
            _write_json(self._dir(draft_id) / "meta.json", meta)

    def draft_dir(self, draft_id: str) -> Path:
        return self._dir(draft_id)

    def consecutive_quality_failures(self, draft_id: str) -> int:
        # 마지막 통과 이후 실패한 서로 다른 버전(해시) 수. 같은 내용을 다시 검사해도 늘지 않는다
        failed = set()
        for record in reversed(self.meta(draft_id).get("quality", [])):
            if record["passed"]:
                break
            failed.add(record["hash"])
        return len(failed)

    def approval_request(self, draft_id: str) -> Optional[dict]:
        """지금 판의 마지막 승인 요청. 요청한 뒤에 내용이 바뀌었으면 None."""
        requests = self.meta(draft_id).get("approval_requests", [])
        return requests[-1] if requests and requests[-1]["hash"] == self.content_hash(draft_id) else None

    def record_approval_request(self, draft_id: str, mode: str = "required") -> dict:
        with self._lock():
            if self.status(draft_id) != "ready":
                raise StoreError(f"품질 검사를 통과한 지금 버전만 승인을 요청할 수 있다 (지금: {self.status(draft_id)})")
            waiting = [s["draft_id"] for s in self.list_drafts()
                       if s["status"] == "awaiting_approval" and s["approval_mode"] == mode]
            limit = self.config.max_pending_veto if mode == "veto" else self.config.max_pending_approval
            if len(waiting) >= limit:
                raise StoreError(f"이미 승인을 기다리는 초안이 있다: {', '.join(waiting)}")
            meta = self.meta(draft_id)
            record = {"at": self._ts(), "hash": self.content_hash(draft_id), "mode": mode}
            meta["approval_requests"].append(record)
            _write_json(self._dir(draft_id) / "meta.json", meta)
        return record

    def open_veto_window(self, draft_id: str, content_hash: str, publish_after: str) -> None:
        """운영자에게 알린 뒤에만 부른다. 알린 판이 지금 판과 다르거나 그새 요청이 승인 모드로 바뀌었으면 열지 않는다."""
        with self._lock():
            meta = self.meta(draft_id)
            request = meta["approval_requests"][-1]
            if request["hash"] != content_hash or request.get("mode") != "veto" \
                    or self.content_hash(draft_id) != content_hash:
                raise StoreError("알린 뒤에 초안이나 모드가 바뀌어 거부 창을 열지 않았다")
            request["publish_after"] = publish_after
            _write_json(self._dir(draft_id) / "meta.json", meta)

    def require_approval(self, draft_id: str) -> None:
        """마지막 요청을 사람 승인으로 돌린다. 열린 거부 창은 닫힌다."""
        with self._lock():
            meta = self.meta(draft_id)
            if meta.get("approval_requests"):
                meta["approval_requests"][-1]["mode"] = "required"
                meta["approval_requests"][-1].pop("publish_after", None)
                _write_json(self._dir(draft_id) / "meta.json", meta)

    def record_approval_message(self, draft_id: str, content_hash: str, channel_id: str, message_id: str) -> None:
        """승인 요청을 보낸 디스코드 메시지의 위치. 결정이 나면 이 메시지의 버튼을 걷어내는 데 쓴다."""
        with self._lock():
            meta = self.meta(draft_id)
            for request in reversed(meta.get("approval_requests", [])):
                if request["hash"] == content_hash:
                    request["message"] = {"channel_id": str(channel_id), "message_id": str(message_id)}
                    _write_json(self._dir(draft_id) / "meta.json", meta)
                    return

    def approval_message_ref(self, draft_id: str, content_hash: str) -> Optional[dict]:
        for request in reversed(self.meta(draft_id).get("approval_requests", [])):
            if request["hash"] == content_hash and request.get("message"):
                return request["message"]
        return None

    def preview_record(self, draft_id: str) -> Optional[dict]:
        return self.meta(draft_id).get("preview")

    def set_preview(self, draft_id: str, token: str, content_hash: str) -> dict:
        with self._lock():
            meta = self.meta(draft_id)
            meta["preview"] = {"token": token, "hash": content_hash, "at": self._ts()}
            _write_json(self._dir(draft_id) / "meta.json", meta)
            return meta["preview"]

    def mark_published(self, draft_id: str, record: dict) -> None:
        with self._lock():
            meta = self.meta(draft_id)
            meta["published"] = record
            _write_json(self._dir(draft_id) / "meta.json", meta)

    def mark_unpublished(self, draft_id: str, record: dict) -> None:
        # 운영자가 내렸다 (unpublish.py). published 기록은 그대로 두고 옆에 남긴다
        with self._lock():
            meta = self.meta(draft_id)
            meta["unpublished"] = record
            _write_json(self._dir(draft_id) / "meta.json", meta)

    def passed_quality(self, draft_id: str) -> bool:
        return self._passed_quality(self.meta(draft_id), self.content_hash(draft_id))

    def mark_held(self, draft_id: str, reason: str) -> None:
        with self._lock():
            meta = self.meta(draft_id)
            meta["held"] = {"at": self._ts(), "reason": reason}
            _write_json(self._dir(draft_id) / "meta.json", meta)

    # ── 쓰기 (사람: review 명령) ──────────────────────────

    def record_decision(self, draft_id: str, decision: str, reason: Optional[str] = None,
                        by: str = "operator", via: str = "cli", expect_hash: Optional[str] = None,
                        reason_kind: str = "content") -> dict:
        """expect_hash: 사람이 본 버전의 해시(앞부분만 가능). 지금 해시와 다르면 거부한다.
        디스코드 버튼처럼 본 시점과 누른 시점 사이에 초안이 바뀔 수 있는 곳에서 쓴다."""
        if decision not in ("approved", "rejected"):
            raise StoreError(f"결정은 approved 또는 rejected다: {decision!r}")
        if reason_kind not in REASON_KINDS:
            raise StoreError(f"반려 종류는 {', '.join(REASON_KINDS)} 중 하나다: {reason_kind!r}")
        with self._lock():
            status = self.status(draft_id)
            h = self.content_hash(draft_id)
            if expect_hash and not h.startswith(expect_hash):
                raise StoreError("본 뒤에 초안이 바뀌었다. 최신 승인 요청 메시지에서 다시 확인해라")
            if decision == "approved":
                if status != "awaiting_approval":
                    raise StoreError(f"승인 대기 중인 초안만 승인할 수 있다 (지금: {STATUS_LABELS[status]})")
                if not self._passed_quality(self.meta(draft_id), h):
                    raise StoreError("품질 검사를 통과한 버전과 지금 내용이 다르다")
            else:
                if status not in ("awaiting_approval", "approved"):
                    raise StoreError(f"승인 대기 또는 승인된 초안만 반려할 수 있다 (지금: {STATUS_LABELS[status]})")
                if not (reason or "").strip():
                    raise StoreError("반려 사유가 필요하다. Huninn은 이 사유를 보고 고친다")
            record = {"at": self._ts(), "decision": decision, "hash": h, "by": by, "via": via}
            if decision == "rejected":
                record["reason"] = reason.strip()
                record["reason_kind"] = reason_kind
            data = _read_json(self._approval_path(draft_id), {"draft_id": draft_id, "decisions": []})
            data["decisions"].append(record)
            _write_json(self._approval_path(draft_id), data)
        return record
