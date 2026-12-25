"""자동 심사 그림자 운영 (docs/phase2.md 3.3·3.4). 심사 결과로는 아무것도 막지 않는다.

승인 요청을 보낸 뒤 다른 모델(agy, Gemini)이 같은 판을 심사하고, 결과를 초안 meta.json의 ai_review[]에 남긴다.
- Huninn에게 돌려주지 않는다. 결과를 보고 글을 고치면 사람 결정과 비교할 수 없다
- #승인 메시지에는 사람이 결정한 뒤에만 붙인다. 먼저 보이면 사람 결정이 심사에 끌려간다
- 실패해도 승인 요청과 사이클은 그대로다. 실패는 로그와 장부에만 남긴다
사람 결정과의 일치율: python -m blogops.ai_review report
지난 기록으로 미리 재기(참고용): python -m blogops.ai_review backtest <모델>
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from . import frontmatter, log, polish, records, usage
from .config import Config
from .store import Store, StoreError

# 다듬는 모델(Hydrogen)과 다른 모델을 쓴다. 고른 근거는 docs/engines.md 9절. BLOGOPS_REVIEW_MODEL로 바꾼다
DEFAULT_MODEL = "gemini-helium-high"
TIMEOUT = 4 * 60  # 다듬기(최대 14분) 뒤에 돌아도 사이클 25분 안에 들게 짧게 둔다
WEEKLY_CALLS = 14  # 최근 7일의 agy 호출(다듬기 + 심사)이 이만큼이면 심사를 건너뛴다. 하루 다듬기 1 + 심사 1
MIN_TOPIC_SCORE = 3  # 글감 점수가 이보다 낮으면 불통과
REJECTIONS, TITLES, COMMITS, CYCLES = 20, 20, 40, 20  # 심사 입력에 넣는 최근 기록 수
GATE_DECISIONS, GATE_EXCESS = 5, 0.30  # 게이트 3a (docs/phase2.md 3.6)
SCHEMA = {
    "type": "object",
    "properties": {
        "topic_score": {"type": "integer", "minimum": 1, "maximum": 5},
        "topic_reason": {"type": "string"},
        "title_ok": {"type": "boolean"},
        "title_reason": {"type": "string"},
        "unsupported_claims": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["topic_score", "topic_reason", "title_ok", "title_reason", "unsupported_claims"],
}


class ReviewError(Exception):
    pass


def enabled(config: Config) -> bool:
    return polish._setting(config, "BLOGOPS_REVIEW").lower() == "shadow"


def model(config: Config) -> str:
    return polish._setting(config, "BLOGOPS_REVIEW_MODEL") or DEFAULT_MODEL


def quota_block(config: Config) -> Optional[str]:
    """심사를 건너뛸 이유. 다듬기와 심사가 같은 주간 쿼터를 쓰는데, 다듬기가 쿼터에 걸리면 승인 요청이 보류된다.
    그래서 쿼터는 다듬기가 먼저다 (2026-12-25 시험 호출로 주간 쿼터를 다 쓴 일이 있다)."""
    since = config.now() - timedelta(days=7)
    calls = [r for r in usage.read(config) if r.get("provider") == "google" and r.get("api") == "agy"
             and datetime.fromisoformat(r["ts"]) >= since]
    if any(r.get("error_kind") == "quota" for r in calls):
        return "최근 7일 안에 Google 쿼터에 걸렸다"
    if len(calls) >= WEEKLY_CALLS:
        return f"최근 7일 agy 호출이 {len(calls)}회다 (상한 {WEEKLY_CALLS}회)"
    return None


# ── 입력 ─────────────────────────────────────────────

def _writing_rules(config: Config) -> str:
    """전략 문서의 "글을 쓸 때" 절."""
    text = (config.state_dir / "strategy.md").read_text(encoding="utf-8")
    _, found, rest = text.partition("## 글을 쓸 때")
    return rest.split("\n## ", 1)[0].strip() if found else ""


def _cycles(config: Config, before: str) -> list[dict]:
    path = config.logs_dir / "cycles.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            c = json.loads(line)
        except ValueError:
            continue
        if c.get("ts", "") < before:
            rows.append({"at": c.get("ts"), "failed": bool(c.get("is_error")), "model": c.get("model"),
                         "cost_usd_estimate": c.get("total_cost_usd"), "summary": (c.get("result") or "")[:400]})
    return rows[-CYCLES:]


def build_input(config: Config, store: Store, draft_id: str, text: str, before: str) -> dict:
    """심사 모델이 보는 것. before(ISO 시각) 뒤의 기록은 넣지 않는다. 지난 초안을 다시 심사할 때
    그 초안의 반려 사유가 입력에 섞이지 않게 하려는 것이다."""
    fields, body = frontmatter.parse(text)
    rejections = [r for r in store.rejections(limit=10_000) if r["at"] < before][:REJECTIONS]
    posts = [p for p in records.site_posts(config) if p["lang"] == "ko" and p["date"] and p["date"] < before
             and not draft_id.endswith("-" + p["slug"])]
    posts.sort(key=lambda p: p["date"], reverse=True)
    commits = [c for c in records.git_log(config, "ops", limit=100) if c["date"] < before][:COMMITS]
    return {
        "draft": {"title": fields.get("title"), "description": fields.get("description"),
                  "series": store.meta(draft_id).get("series"), "sources": fields.get("sources") or [], "body": body},
        "writing_rules": _writing_rules(config),
        "past_rejections": [{"title": r["title"], "reason": r["reason"]} for r in rejections],
        "recent_posts": [{"title": p["title"], "description": p["description"]} for p in posts[:TITLES]],
        "records": {"commits": [{"date": c["date"], "subject": c["subject"], "body": c["body"][:500]} for c in commits],
                    "cycles": _cycles(config, before)},
    }


def build_prompt(config: Config, payload: dict) -> str:
    instructions = (config.root / "ops" / "huninn" / "review-prompt.md").read_text(encoding="utf-8")
    return f"{instructions}\n\n## 심사할 자료 (JSON)\n\n{json.dumps(payload, ensure_ascii=False)}\n"


# ── 실행 ─────────────────────────────────────────────

def parse_output(stdout: str) -> tuple[dict, dict]:
    try:
        outer = json.loads(stdout)
    except ValueError:
        raise ReviewError(f"agy 출력이 JSON이 아니다: {stdout.strip()[:200]!r}") from None
    if not isinstance(outer, dict) or str(outer.get("status") or "SUCCESS").upper() not in ("SUCCESS", "OK"):
        raise ReviewError(f"agy가 실패했다: {str(outer)[:200]}")
    result = outer.get("structured_output")
    if not isinstance(result, dict):
        try:
            result = polish._json_text(str(outer.get("response") or outer.get("result") or ""))
        except ValueError:
            raise ReviewError("agy 출력에서 심사 결과를 찾지 못했다") from None
    score, claims = result.get("topic_score"), result.get("unsupported_claims")
    if type(score) is not int or not 1 <= score <= 5 or type(result.get("title_ok")) is not bool \
            or not isinstance(claims, list):
        raise ReviewError(f"심사 결과의 형식이 다르다: {str(result)[:200]}")
    used = outer.get("usage")
    return result, used if isinstance(used, dict) else {}


def judge(result: dict) -> dict:
    """점수와 목록을 판정으로 바꾼다. 통과 기준은 모델이 아니라 코드가 정한다."""
    reasons = []
    if result["topic_score"] < MIN_TOPIC_SCORE:
        reasons.append(f"글감 {result['topic_score']}점: {str(result.get('topic_reason') or '')[:300]}")
    if not result["title_ok"]:
        reasons.append(f"제목: {str(result.get('title_reason') or '')[:300]}")
    claims = [str(c)[:300] for c in result["unsupported_claims"] if str(c).strip()]
    if claims:
        reasons.append(f"출처 없는 운영자 관련 문장 {len(claims)}개")
    return {"verdict": "fail" if reasons else "pass", "topic_score": result["topic_score"],
            "title_ok": result["title_ok"], "unsupported_claims": claims, "reasons": reasons}


def notes(series: Optional[str], text: str) -> list[str]:
    # 실험 결과를 인용한 운영기도 네 편 승인된 적이 있어(2026-12) 판정에는 넣지 않고 적어만 둔다
    if "experiments/results/" in text and not str(series or "").startswith("pi-"):
        return ["실험 결과를 인용하는데 시리즈가 Pi 실측이 아니다"]
    return []


def run_model(config: Config, prompt: str, review_model: str, runner: Optional[polish.Runner] = None) -> tuple[dict, dict]:
    if not polish.agy_home().is_dir():
        raise ReviewError(f"agy용 HOME이 없다: {polish.agy_home()}")
    cmd = polish.command(prompt, review_model, schema=SCHEMA, timeout=TIMEOUT)
    with tempfile.TemporaryDirectory(prefix="huninn-review-") as tmp:
        code, out, err = (runner or polish._run)(cmd, polish.agy_env(), Path(tmp), TIMEOUT + 15)
    if code != 0:
        raise ReviewError(f"agy 종료 코드 {code}: {(err or out).strip()[-300:]}")
    return parse_output(out)


def shadow(config: Config, store: Store, draft_id: str, runner: Optional[polish.Runner] = None,
           enforced: bool = False) -> Optional[dict]:
    """지금 판을 심사해 기록한다. 어떤 오류도 밖으로 내보내지 않는다."""
    started, review_model = time.monotonic(), None
    try:
        if not enabled(config):
            return None
        review_model = model(config)
        current = store.content_hash(draft_id)
        if any(e["hash"] == current and e["model"] == review_model for e in reviews(store, draft_id)):
            return None
        blocked = quota_block(config)
        if blocked:
            log.append(config, "ai_review", "huninn", draft_id=draft_id, model=review_model, status="skipped",
                       reason=blocked)
            return None
        text = store.version_text(draft_id, current)
        entry = {"at": store._ts(), "hash": current, "model": review_model}
        result, used = run_model(config, build_prompt(config, build_input(config, store, draft_id, text, entry["at"])),
                                 review_model, runner)
        entry.update(judge(result), notes=notes(store.meta(draft_id).get("series"), text), usage=used, enforced=enforced)
        store.record_ai_review(draft_id, entry)
        log.append(config, "ai_review", "huninn", draft_id=draft_id, hash=current, model=review_model,
                   status="done", verdict=entry["verdict"])
        _ledger(config, draft_id, review_model, started, tokens=usage.agy_tokens(used))
        return entry
    except Exception as e:  # 그림자 심사가 승인 요청의 성공을 실패로 바꾸면 안 된다
        try:
            kind = polish.failure_kind(str(e))
            log.append(config, "ai_review", "huninn", draft_id=draft_id, model=review_model, status="failed",
                       kind=kind, error=f"{type(e).__name__}: {e}"[:500])
            if review_model:
                _ledger(config, draft_id, review_model, started, ok=False, error_kind=kind)
        except Exception as log_error:
            print(f"ai_review: 실패를 기록하지 못했다: {log_error}", file=sys.stderr)
        return None


def enforce(config: Config, store: Store, draft_id: str, runner: Optional[polish.Runner] = None) -> Optional[dict]:
    """veto 모드의 심사. 지금 판의 결과를 돌려주고, 심사하지 못했으면 None (부른 쪽이 사람 승인으로 돌린다)."""
    if not enabled(config):
        return None
    current, review_model = store.content_hash(draft_id), model(config)
    for e in reversed(reviews(store, draft_id)):
        if e["hash"] == current and e["model"] == review_model:
            return e
    return shadow(config, store, draft_id, runner, enforced=True)


def draft_failures(store: Store, draft_id: str) -> int:
    return len({e["hash"] for e in reviews(store, draft_id) if e.get("enforced") and e["verdict"] == "fail"})


def series_failures(store: Store, series: str) -> int:
    """이 시리즈에서 veto 심사가 마지막으로 통과한 뒤 이어진 불통과 수."""
    entries = sorted((e for d in store.list_drafts() if d["series"] == series
                      for e in reviews(store, d["draft_id"]) if e.get("enforced")), key=lambda e: e["at"])
    count = 0
    for e in reversed(entries):
        if e["verdict"] != "fail":
            break
        count += 1
    return count


def _ledger(config: Config, draft_id: str, review_model: str, started: float, **extra) -> None:
    polish._ledger(config, draft_id, review_model, purpose="review",
                   ms=int((time.monotonic() - started) * 1000), **extra)


# ── 결과 ─────────────────────────────────────────────

def reviews(store: Store, draft_id: str) -> list[dict]:
    return store.meta(draft_id).get("ai_review", [])


def line(store: Store, draft_id: str, content_hash: str) -> Optional[str]:
    """결정이 난 #승인 메시지에 붙일 한 줄."""
    found = [e for e in reviews(store, draft_id) if e["hash"] == content_hash]
    if not found:
        return None
    e = found[-1]
    head = f"자동 심사(시험, {e['model']}): {'통과' if e['verdict'] == 'pass' else '불통과'} · 글감 {e['topic_score']}/5"
    return " · ".join([head, *e["reasons"]])[:500]


def outcome(verdict: str, decision: str) -> str:
    if decision == "approved":
        return "agree" if verdict == "pass" else "excess"
    return "missed" if verdict == "pass" else "agree"


def report(store: Store) -> list[dict]:
    """시리즈·모델별 일치율. 절차 반려(reason_kind=process)와 심사가 없는 결정은 뺀다."""
    groups: dict = {}
    for d in store.list_drafts():
        by_version = {(e["hash"], e["model"]): e for e in reviews(store, d["draft_id"])}
        final = {dec["hash"]: dec for dec in store.decisions(d["draft_id"])}  # 같은 판이면 마지막 결정
        for (content_hash, review_model), e in by_version.items():
            dec = final.get(content_hash)
            if not dec or dec.get("reason_kind") == "process":
                continue
            g = groups.setdefault((d["series"], review_model), {"agree": 0, "missed": 0, "excess": 0, "approved": 0})
            g[outcome(e["verdict"], dec["decision"])] += 1
            g["approved"] += dec["decision"] == "approved"
    rows = []
    for (series, review_model), g in sorted(groups.items()):
        total = g["agree"] + g["missed"] + g["excess"]
        rate = g["excess"] / g["approved"] if g["approved"] else 0.0  # 사람이 승인한 것 중 심사가 막았을 비율
        rows.append({"series": series, "model": review_model, "decisions": total, **g, "excess_rate": round(rate, 2),
                     "gate_3a": total >= GATE_DECISIONS and g["missed"] == 0 and rate <= GATE_EXCESS})
    return rows


def backtest(config: Config, store: Store, review_model: str, draft_ids: list[str], workers: int = 4) -> list[dict]:
    """사람이 이미 결정한 판을 그때까지의 기록만 주고 심사한다. 초안 기록에는 쓰지 않는다(참고용)."""
    def one(draft_id: str) -> dict:
        dec = store.decisions(draft_id)[-1]
        row = {"draft_id": draft_id, "decision": dec["decision"], "human_reason": dec.get("reason")}
        text = store.version_text(draft_id, dec["hash"])
        if text is None:
            return {**row, "error": "결정한 판이 남아 있지 않다"}
        try:
            payload = build_input(config, store, draft_id, text, dec["at"])
            result, _ = run_model(config, build_prompt(config, payload), review_model)
        except (ReviewError, polish.PolishError, OSError) as e:
            return {**row, "error": str(e)[:300]}
        verdict = judge(result)
        return {**row, **verdict, "outcome": outcome(verdict["verdict"], dec["decision"])}
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(one, draft_ids))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="blogops.ai_review", description="자동 심사 그림자 운영")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("report", help="사람 결정과의 일치율")
    p = sub.add_parser("backtest", help="이미 결정한 초안을 다시 심사 (참고용, 기록하지 않는다)")
    p.add_argument("model")
    p.add_argument("draft_ids", nargs="+")
    args = parser.parse_args(argv)
    config = Config.from_env()
    store = Store(config)
    try:
        rows = report(store) if args.command == "report" else \
            backtest(config, store, args.model, args.draft_ids)
    except (StoreError, OSError) as e:
        print(f"ai_review: {e}", file=sys.stderr)
        return 1
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    if not rows:
        print("아직 비교할 결정이 없다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
