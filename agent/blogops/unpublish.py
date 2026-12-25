"""발행한 글 내리기 (docs/phase2.md 3.5). 사람만 한다. Huninn의 툴(server.py)에는 없다.

    review unpublish <슬러그> "<사유>"   작업실·매장 셸에서 바로 내린다
    디스코드 /unpublish                  봇이 요청 파일(logs/.unpublish-request)만 쓰고,
                                         huninn-unpublish.path가 python -m blogops.unpublish --from-request를 돌린다

봇은 사이트 레포에 쓸 수 없고(ReadWritePaths) 메모리 상한이 200M라 Hugo 빌드를 직접 하지 않는다.
반려 직후 사이클(ondemand.py)과 같은 방식으로, 실제 일은 사이클과 같은 제한의 서비스가 한다.

내리는 순서
1. 사이클 잠금(logs/.cycle.lock)을 잡는다. 사이클이 사이트 레포를 만지는 동안에는 기다리거나(서비스) 거절한다(셸)
2. content/posts/<슬러그>/를 git rm, 실제 빌드. 빌드가 실패하면 되돌린다
3. 운영자 이름으로 커밋(content(human): ... 내림, 사유 포함)하고 push (겹치면 rebase 후 한 번 더)
4. 공개 주소가 404인지 확인
5. 초안 기록에 unpublished를 남기고(상태 "내림", 다시 발행되지 않는다) 글감을 blocked로 바꾼다
6. IndexNow로 바뀐 주소를 알리고(키가 없으면 건너뜀), #일일요약에 남긴다
초안·승인 기록과 커밋 이력은 지우지 않는다.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from . import approval_mode, backlog, frontmatter, indexnow, log, notify, publish, records
from .config import Config
from .env import EnvError
from .fileio import write_atomic
from .notify import NotifyError
from .store import SLUG_RE, Store

REQUEST_FILE = ".unpublish-request"
PATH_UNIT = "huninn-unpublish.path"
LOCK_WAIT = 25 * 60  # 서비스는 사이클이 끝나기를 기다린다(사이클 제한 25분)

Gone = Callable[[str], bool]


class UnpublishError(Exception):
    pass


def request_path(config: Config) -> Path:
    return config.logs_dir / REQUEST_FILE


def _lock(config: Config, wait: float):
    config.logs_dir.mkdir(parents=True, exist_ok=True)
    f = open(config.logs_dir / ".cycle.lock", "w")
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if time.monotonic() >= deadline:
                f.close()
                raise UnpublishError("사이클이 돌고 있어 내리지 못했다. 사이클이 끝난 뒤 다시 해라") from None
            time.sleep(5)


def verify_gone(url: str, tries: int = 3, wait: float = 5.0) -> bool:
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Huninn-blogops/0.1"})
            with urllib.request.urlopen(req, timeout=20):
                pass
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return True
        except OSError:
            pass
        if attempt < tries - 1:
            time.sleep(wait)
    return False


def find_draft(store: Store, slug: str) -> Optional[str]:
    for d in store.list_drafts():
        published = d.get("published") or {}
        if re.search(rf"/posts/{re.escape(slug)}/?$", published.get("url") or ""):
            return d["draft_id"]
    return None


def _commit_message(slug: str, title: str, langs: list[str], reason: str, via: str, draft_id: Optional[str]) -> str:
    return (f"content(human): {title} 내림\n\n"
            f"- content/posts/{slug}/ 삭제 ({', '.join(langs)}판과 그림)\n"
            + (f"- 초안 {draft_id}의 기록은 남긴다 (상태: 내림)\n" if draft_id else "") +
            f"\n왜: {reason}\n"
            f"확인: 운영자가 {via}로 내림, 실제 빌드 성공\n")


def unpublish_post(config: Config, store: Store, slug: str, reason: str, *, via: str = "cli",
                   lock_wait: float = 0, gone: Optional[Gone] = None, transport=None, indexer=None) -> dict:
    if not SLUG_RE.match(slug or ""):
        raise UnpublishError(f"슬러그 형식이 아니다: {slug!r}")
    if not (reason or "").strip():
        raise UnpublishError("내리는 사유가 필요하다. 커밋 메시지에 공개로 남는다")
    reason = reason.strip()
    site = config.site_dir
    post = site / "content" / "posts" / slug
    if not post.is_dir():
        raise UnpublishError(f"발행된 글이 없다: {slug}")
    langs = sorted(p.name.split(".")[1] for p in post.glob("index.*.md"))
    title = slug
    if (post / "index.ko.md").exists():
        try:
            title = frontmatter.parse((post / "index.ko.md").read_text(encoding="utf-8"))[0].get("title") or slug
        except ValueError:
            pass
    draft_id = find_draft(store, slug)
    base = records.site_base_url(config)
    urls = [f"{base}/posts/{slug}/"] + ([f"{base}/en/posts/{slug}/"] if "en" in langs else [])

    lock = _lock(config, lock_wait)
    try:
        rel = f"content/posts/{slug}"
        result = publish._git(site, "rm", "-r", "-q", "--", rel)
        if result.returncode != 0:
            raise UnpublishError(f"git rm이 실패했다: {(result.stderr or result.stdout).strip()[-300:]}")
        build = publish._real_build(site)
        if build.returncode != 0:
            publish._git(site, "reset", "-q", "--", rel)
            publish._git(site, "checkout", "-q", "--", rel)
            publish._real_build(site)
            raise UnpublishError(f"빌드가 실패해 되돌렸다: {(build.stderr or build.stdout).strip()[-300:]}")
        message = _commit_message(slug, title, langs, reason, via, draft_id)
        # 운영자가 한 일이라 작성자는 레포 설정(운영자)이다. Huninn 이름으로 커밋하지 않는다
        result = publish._git(site, "commit", "-q", "-F", "-", "--", rel, stdin=message)
        if result.returncode != 0:
            raise UnpublishError(f"커밋하지 못했다: {(result.stderr or result.stdout).strip()[-300:]}")
        commit = publish._git(site, "rev-parse", "--short=12", "HEAD").stdout.strip()
        pushed = publish._push(site)
    finally:
        lock.close()

    warnings = []
    if not pushed:
        warnings.append("push하지 못했다. 사이트에서는 내려갔지만 GitHub에는 아직 남아 있다")
    verified = all((gone or verify_gone)(u) for u in urls)
    if not verified:
        warnings.append(f"공개 주소가 아직 열린다(캐시일 수 있다): {', '.join(urls)}")
    at = config.now().isoformat(timespec="seconds")
    record = {"at": at, "slug": slug, "title": title, "urls": urls, "commit": commit, "pushed": pushed,
              "verified": verified, "reason": reason, "by": "operator", "via": via, "draft_id": draft_id}
    if draft_id:
        store.mark_unpublished(draft_id, {k: record[k] for k in ("at", "reason", "via", "commit")})
        series = store.meta(draft_id)["series"]
        if approval_mode.effective(config, series) != "required":
            problem = approval_mode.alert(config, approval_mode.demote(
                config, store, series, f"운영자가 발행된 글 `{slug}`를 내렸다", by="operator"), transport)
            if problem:
                warnings.append(problem)
        backlog_id = store.meta(draft_id).get("backlog_id")
        if backlog_id:
            try:
                backlog.set_status(config, backlog_id, "blocked", note=f"운영자가 글을 내림: {reason}")
            except backlog.BacklogError as e:
                warnings.append(f"글감을 blocked로 바꾸지 못했다: {e}")
    try:
        (indexer or indexnow.request_indexing)(config, urls)
    except indexnow.IndexNowError as e:
        if "키 파일" not in str(e):  # 키가 없는 것은 아직 IndexNow를 켜지 않은 것이라 경고하지 않는다
            warnings.append(f"IndexNow에 알리지 못했다: {e}")
    log.append(config, "unpublish_post", "operator", warnings=warnings, **record)
    text = (f"🗑 운영자가 글을 내렸다: **{title}** (`{slug}`, {via})\n사유: {reason}"
            + ("".join(f"\n주의: {w}" for w in warnings)))
    try:
        notify.send(config, "daily", text, transport=transport)
    except (NotifyError, EnvError, OSError) as e:
        warnings.append(f"#일일요약에 알리지 못했다: {e}")
    return {**record, "warnings": warnings}


# ── 디스코드에서 온 요청 (봇 → 요청 파일 → path 유닛 → 이 모듈) ──────────────

def request(config: Config, slug: str, reason: str, via: str = "discord") -> dict:
    """봇이 부른다. 지켜보는 path 유닛이 없으면 unwatched. 이미 요청이 있으면 busy."""
    from . import ondemand  # 같은 systemctl 확인을 쓴다
    if not SLUG_RE.match(slug or ""):
        raise UnpublishError(f"슬러그 형식이 아니다: {slug!r}")
    if not (reason or "").strip():
        raise UnpublishError("내리는 사유가 필요하다")
    if not (config.site_dir / "content" / "posts" / slug).is_dir():
        raise UnpublishError(f"발행된 글이 없다: {slug}")
    if not ondemand.watcher_active(config, unit=PATH_UNIT, target=request_path(config)):
        log.append(config, "unpublish_requested", "operator", granted=False, reason="unwatched", slug=slug)
        return {"status": "unwatched"}
    if request_path(config).exists():
        return {"status": "busy"}
    write_atomic(request_path(config), json.dumps({"at": config.now().isoformat(timespec="seconds"), "slug": slug,
                                                   "reason": reason.strip(), "via": via}, ensure_ascii=False) + "\n")
    log.append(config, "unpublish_requested", "operator", granted=True, slug=slug, via=via)
    return {"status": "requested"}


def run_request(config: Config, store: Store, transport=None, **kw) -> Optional[dict]:
    """서비스가 부른다. 요청 파일을 읽고 지운 뒤 내린다. 실패하면 #긴급으로 알리고 UnpublishError."""
    path = request_path(config)
    if not path.exists():
        return None
    try:
        req = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        path.unlink(missing_ok=True)
        raise UnpublishError(f"요청 파일을 읽지 못했다: {e}") from None
    path.unlink(missing_ok=True)  # 실패해도 같은 요청으로 계속 돌지 않는다
    try:
        return unpublish_post(config, store, req.get("slug", ""), req.get("reason", ""),
                              via=req.get("via") or "discord", lock_wait=LOCK_WAIT, transport=transport, **kw)
    except Exception as e:
        try:
            notify.notify_human(config, "critical", f"글을 내리지 못했다 (`{req.get('slug')}`): {e}. "
                                "Pi에서 review unpublish로 다시 해라", transport=transport)
        except (NotifyError, EnvError, OSError):
            pass
        log.append(config, "unpublish_failed", "operator", slug=req.get("slug"), error=str(e))
        raise


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blogops.unpublish", description="디스코드 /unpublish 요청 처리")
    parser.add_argument("--from-request", action="store_true", required=True,
                        help="logs/.unpublish-request를 읽어 내린다 (huninn-unpublish.service)")
    parser.parse_args(argv)
    config = Config.from_env()
    try:
        result = run_request(config, Store(config))
    except Exception as e:
        print(f"내리지 못했다: {e}", file=sys.stderr)
        return 1
    if result is None:
        print("요청이 없다")
        return 0
    print(f"내렸다: {result['slug']} ({result['commit']})")
    for w in result["warnings"]:
        print(f"주의: {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
