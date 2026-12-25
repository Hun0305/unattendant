"""초안 다듬기: Claude가 쓴 한국어 초안을 agy(Gemini)로 다듬는다 (docs/blogops.md 13절, docs/engines.md 8절).

흐름 (한 초안에 대해. 2026-12-01 운영자 결정: 나가는 글은 언제나 Gemini가 마지막으로 다듬은 판이다)
1. polish_draft: 한국어판 제목·요약·본문을 agy에 넘겨 다듬은 판을 받는다. 받은 판을 원본과 대조해
   (숫자, 링크, 코드, 그림, 분량) 통과하면 바로 반영한다(update_draft와 같은 경로, 품질 검사부터 다시).
   Claude가 반영 여부를 고르지 않는다. 받은 판은 초안 폴더 polish/에 남긴다.
2. 대조에 걸리거나 agy가 실패하면(시간 초과·인증·쿼터) 보류: 승인을 요청하지 않고 #긴급으로 알린 뒤
   다음 사이클에 다시 한다. 같은 판은 하루 한 번만 agy에 넘긴다(high는 한 번에 최대 14분).
3. 다듬기를 켜 둔 동안(BLOGOPS_POLISH=agy)에는 지금 판이 Gemini가 다듬어 반영한 판 그대로여야 승인을 요청할 수 있다.
   반영 뒤에 고치면(품질 검사 수정, 반려 반영) 다시 polish_draft를 거친다.

agy는 글만 받아 글만 돌려주는 용도다. blogops 툴을 주지 않고, 빈 임시 폴더에서, Huninn 전용 HOME으로,
비밀값이 없는 환경변수로 돌린다. 기본 도구를 끄는 방법은 docs/engines.md 6절 시험(T3·T4)으로 확인한다.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import difflib
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Optional

from . import env, log, quality, usage
from .config import Config, find_tool
from .store import Store, StoreError

# 2026-12-24에 gemini-4-carbon-*가 agy 모델 목록에서 사라져 다듬기가 멈췄다. 고른 근거는 docs/engines.md 9절
DEFAULT_MODEL = "gemini-4-hydrogen-high"  # BLOGOPS_POLISH_MODEL로 바꾼다 (agy models)
TIMEOUT = 14 * 60  # agy --print-timeout. cycle.py의 MCP 툴 제한(15분)보다 짧다.
# 2026-12-01 본문 2,876자: medium 240초(thinking 16.5k), high 355초(thinking 30.5k). 본문 상한(6,000자)·high면 12분쯤이다
MAX_TRIES_PER_VERSION = 1  # 같은 판을 하루(사이클)에 agy에 넘기는 횟수. high는 길어서 두 번이면 사이클 25분을 넘는다
LENGTH_RANGE = (0.7, 1.3)  # 다듬은 본문 길이 / 원본 길이
POLISH_DIR = "polish"  # 초안 폴더 아래. 하위 폴더라 해시·발행 복사에 들어가지 않는다

NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
CODE_BLOCK_RE = re.compile(r"```.*?```", re.S)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "description": {"type": "string"},
        "body": {"type": "string"},
        "changes": {"type": "string"},
    },
    "required": ["title", "description", "body", "changes"],
}

# 다듬기에는 툴이 필요 없다. --sandbox만으로는 셸·파일 읽기·작업 폴더 쓰기가 막히지 않았다 (engines.md 8절 T3·T4).
# deny가 allow보다 앞서므로 agy 설정 파일에 무엇이 있든 이 규칙이 이긴다
SETTINGS = {
    "permissions": {"deny": ["command(*)", "read_file(*)", "write_file(*)",
                             "read_url(*)", "execute_url(*)", "mcp(*)"]},
    "allowNonWorkspaceAccess": False,
    "toolPermission": "strict",
}

Runner = Callable[[list[str], dict, Path, float], tuple[int, str, str]]


class PolishError(Exception):
    pass


class PolishTimeout(PolishError):
    pass


def _setting(config: Config, key: str) -> str:
    # 프로세스 환경변수가 먼저, 없으면 huninn.env (env.py와 같은 순서). 사이클 유닛에는 EnvironmentFile이 없다
    return (os.environ.get(key) or env.load(config).get(key) or "").strip()


def enabled(config: Config) -> bool:
    return _setting(config, "BLOGOPS_POLISH").lower() == "agy"


def model(config: Config) -> str:
    return _setting(config, "BLOGOPS_POLISH_MODEL") or DEFAULT_MODEL


def agy_home() -> Path:
    # cycle.huninn_home()와 같은 곳 아래. 사람용 ~/.gemini는 쓰지 않는다 (docs/engines.md T1)
    base = Path(os.environ.get("HUNINN_HOME") or Path.home() / ".config" / "huninn")
    return base / "agy"


def _ledger(config: Config, draft_id: str, polish_model: str, *, tokens: dict | None = None, ok: bool = True,
            error_kind: str | None = None, ms: int | None = None, purpose: str = "polish") -> None:
    """API 사용 장부 (docs/phase2.md 2절). agy는 Google AI Pro 구독 쿼터로 돈다"""
    usage.record(config, provider="google", api="agy", purpose=purpose, model=polish_model, billing="subscription",
                 tokens=tokens, cycle=os.environ.get("BLOGOPS_CYCLE_ID"), draft_id=draft_id, ok=ok,
                 error_kind=error_kind, ms=ms)


# ── 대조 ─────────────────────────────────────────────

def _numbers(text: str) -> Counter:
    return Counter(NUMBER_RE.findall(text))


def compare(original: dict, polished: dict, config: Config) -> list[str]:
    """다듬은 판이 지켜야 할 것. 제목·요약·문장·소제목 구성은 바꿔도 되고, 사실을 담은 것은 그대로여야 한다."""
    problems = []
    for key in ("title", "description", "body"):
        if not (polished.get(key) or "").strip():
            problems.append(f"다듬은 판의 {key}가 비어 있다")
    if problems:
        return problems
    ob, pb = original["body"], polished["body"]

    before, after = _numbers(quality._prose(ob)), _numbers(quality._prose(pb))
    if before != after:
        lost, added = sorted((before - after).elements()), sorted((after - before).elements())
        problems.append(f"본문 숫자가 원본과 다르다 (빠짐: {lost or '-'}, 생김: {added or '-'})")
    known = set(_numbers(f"{original['title']}\n{original['description']}\n{quality._prose(ob)}"))
    new = sorted(set(_numbers(f"{polished['title']}\n{polished['description']}")) - known)
    if new:
        problems.append(f"제목·요약에 원본에 없는 숫자가 생겼다: {new}")
    if Counter(quality.LINK_RE.findall(ob)) != Counter(quality.LINK_RE.findall(pb)):
        problems.append("링크(주소)가 원본과 다르다")
    if Counter(CODE_BLOCK_RE.findall(ob)) != Counter(CODE_BLOCK_RE.findall(pb)):
        problems.append("코드 블록이 원본과 다르다")
    strip = lambda t: CODE_BLOCK_RE.sub(" ", t)  # noqa: E731
    if set(INLINE_CODE_RE.findall(strip(ob))) != set(INLINE_CODE_RE.findall(strip(pb))):
        problems.append("인라인 코드(`...`)가 원본과 다르다")
    if Counter(m.group(0) for m in quality.FIG_RE.finditer(ob)) != \
            Counter(m.group(0) for m in quality.FIG_RE.finditer(pb)):
        problems.append("그림(fig shortcode)이 원본과 다르다")
    if re.search(r"^# \S", strip(pb), re.M):
        problems.append("본문에 # 제목(h1)이 생겼다")
    ratio = len(pb.strip()) / max(1, len(ob.strip()))
    if not LENGTH_RANGE[0] <= ratio <= LENGTH_RANGE[1]:
        problems.append(f"본문 길이가 원본의 {ratio:.0%}다 (허용 {LENGTH_RANGE[0]:.0%}~{LENGTH_RANGE[1]:.0%})")
    size = len(pb.strip())
    if not config.body_min_chars <= size <= config.body_max_chars:
        problems.append(f"본문 분량이 범위 밖이다: {size}자 ({config.body_min_chars}~{config.body_max_chars}자)")
    return problems


# ── agy 실행 ─────────────────────────────────────────

def command(prompt: str, polish_model: str, schema: dict | None = None, timeout: int = TIMEOUT) -> list[str]:
    binary = os.environ.get("HUNINN_AGY") or find_tool("agy")
    if not binary:
        raise PolishError("agy가 없다")
    return [binary, "-p", prompt,
            "--model", polish_model,
            "--output-format", "json",
            "--json-schema", json.dumps(schema or SCHEMA),
            "--print-timeout", f"{timeout}s",
            "--sandbox",
            "--settings", json.dumps(SETTINGS),
            "--disable-slash-commands"]


def agy_env() -> dict:
    # 비밀값(디스코드·클로드 토큰 등)은 넘기지 않는다. 필요한 것만 새로 만든다
    # 자동 업데이트는 끈다. 버전은 사람이 agy update로 올리고 시험한다 (T8)
    return {"HOME": str(agy_home()), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "AGY_CLI_DISABLE_AUTO_UPDATE": "1"}


def _run(cmd: list[str], env: dict, cwd: Path, timeout: float) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise PolishTimeout(f"agy가 {int(timeout)}초 안에 끝나지 않았다") from None
    return p.returncode, p.stdout, p.stderr


def _json_text(value: str) -> dict:
    text = value.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("객체가 아니다")
    return data


def parse_output(stdout: str) -> tuple[dict, dict]:
    """agy --output-format json의 출력에서 다듬은 판과 사용량을 꺼낸다.
    agy 1.5.20 실측(T2): {"status": "SUCCESS", "response": "<JSON 문자열>", "structured_output": {...},
    "usage": {...}}. structured_output을 먼저 보고, 모르는 형식이면 PolishError."""
    try:
        outer = json.loads(stdout)
    except ValueError:
        raise PolishError(f"agy 출력이 JSON이 아니다: {stdout.strip()[:200]!r}") from None
    if not isinstance(outer, dict):
        raise PolishError("agy 출력 형식을 모른다")
    status = outer.get("status")
    if status and str(status).upper() not in ("SUCCESS", "OK"):
        raise PolishError(f"agy가 실패했다: status={status} {str(outer.get('error') or '')[:200]}".strip())
    if "title" in outer and "body" in outer:
        return outer, {}
    used = outer.get("usage") or {}
    for key in ("structured_output", "result", "response", "text", "output"):
        value = outer.get(key)
        if isinstance(value, dict) and "body" in value:
            return value, used
        if isinstance(value, str) and value.strip():
            try:
                return _json_text(value), used
            except ValueError:
                continue
    raise PolishError(f"agy 출력에서 다듬은 글을 찾지 못했다 (필드: {sorted(outer)})")


def build_prompt(config: Config, draft: dict) -> str:
    instructions = (config.root / "ops" / "huninn" / "polish-prompt.md").read_text(encoding="utf-8")
    payload = {"title": draft["title"], "description": draft["description"], "body": draft["body"]}
    return f"{instructions}\n\n## 다듬을 초안 (JSON)\n\n{json.dumps(payload, ensure_ascii=False)}\n"


# ── 차이 ─────────────────────────────────────────────
# Claude가 반영 여부를 정할 때 "원본에 없던 문장"을 눈대중으로 찾다 틀린 일이 있었다(2026-12-01:
# 원본 "한계" 절에 있던 문장을 추가됐다고 보고 건너뜀). 문장 단위 차이를 같이 돌려준다

SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")
SAME, CLOSE = 0.97, 0.5  # 이 비율 이상이면 같은 문장 / 고친 문장, 아래면 새 문장
DIFF_LIMIT = 15  # 목록 하나에 담는 문장 수


def _sentences(body: str) -> list[str]:
    body = CODE_BLOCK_RE.sub(" ", body)
    out = []
    for part in SENTENCE_RE.split(body):
        part = part.strip().lstrip("#->|* ").strip()
        if len(part) >= 8 and not part.startswith("|"):
            out.append(part)
    return out


def _best(sentence: str, pool: list[str]) -> float:
    best = 0.0
    for other in pool:
        m = difflib.SequenceMatcher(None, sentence, other, autojunk=False)
        if m.real_quick_ratio() <= best or m.quick_ratio() <= best:
            continue
        best = max(best, m.ratio())
        if best >= SAME:
            break
    return best


def diff(original: dict, polished: dict) -> dict:
    """제목·요약의 전후와 본문 문장 단위 차이. added는 원본 어디에도 비슷한 문장이 없는 것이다."""
    result: dict = {}
    for key in ("title", "description"):
        if (original.get(key) or "").strip() != (polished.get(key) or "").strip():
            result[key] = {"before": original.get(key, ""), "after": polished.get(key, "")}
    old, new = _sentences(original.get("body", "")), _sentences(polished.get("body", ""))
    added, rewritten, same = [], 0, 0
    for s in new:
        r = _best(s, old)
        if r >= SAME:
            same += 1
        elif r >= CLOSE:
            rewritten += 1
        else:
            added.append(s)
    removed = [s for s in old if _best(s, new) < CLOSE]
    result["body"] = {"sentences_before": len(old), "sentences_after": len(new), "unchanged": same,
                      "rewritten": rewritten, "added": added[:DIFF_LIMIT], "removed": removed[:DIFF_LIMIT]}
    return result


# ── 툴 ───────────────────────────────────────────────

def _entries(store: Store, draft_id: str) -> list[dict]:
    return store.meta(draft_id).get("polish", [])


def _today(store: Store) -> str:
    return store._ts()[:10]


def failure_kind(error: str) -> str:
    low = error.lower()
    if any(w in low for w in ("timeout", "timed out", "deadline", "초 안에 끝나지")):
        return "timeout"
    if any(w in low for w in ("not logged", "login", "authenticat", "unauthorized", "401", "credential",
                              "invalid_grant", "token expired", "refresh token")):
        return "auth"
    if any(w in low for w in ("quota", "429", "resource_exhausted", "rate limit", "limit exceeded")):
        return "quota"
    return "other"


ADVICE = {
    "auth": "agy 로그인이 풀렸다. 운영자가 `HOME=~/.config/huninn/agy agy`로 다시 로그인해야 한다",
    "quota": "Google 쿼터에 걸렸다. 다음 사이클에 다시 한다",
    "timeout": "agy가 제한 시간 안에 끝나지 않았다. 다음 사이클에 다시 한다",
    "other": "다음 사이클에 다시 한다. 되풀이되면 logs의 polish_draft 오류를 본다",
}


def polish_draft(config: Config, store: Store, draft_id: str, runner: Optional[Runner] = None) -> dict:
    """다듬은 판을 받아 대조를 통과하면 바로 반영한다. 결과의 hold가 true면 오늘은 승인을 요청하지 않는다."""
    if not enabled(config):
        raise PolishError("다듬기가 꺼져 있다 (BLOGOPS_POLISH). 바로 품질 검사와 승인 요청으로 간다")
    status = store.status(draft_id)
    if status in ("awaiting_approval", "approved", "held", "published", "unpublished"):
        raise PolishError(f"다듬을 수 없는 상태다: {status}")
    current = store.content_hash(draft_id)
    if gate(store, draft_id) is None:
        raise PolishError("지금 판은 이미 Gemini가 다듬어 반영한 판이다. check_quality와 request_approval로 간다")
    # 하루 한 번 규칙은 실패한 시도(failed, mismatch)만 센다. 예전 흐름의 proposed·skipped 기록은 시도가 아니다
    today = [e for e in _entries(store, draft_id) if e.get("from_hash") == current and e["at"][:10] == _today(store)
             and e.get("status") in ("failed", "mismatch")]
    if any(e.get("timed_out") for e in today):
        raise PolishError("이 판은 오늘 다듬기가 시간 초과로 끝났다. 승인을 요청하지 않고 다음 사이클에 다시 한다")
    if len(today) >= MAX_TRIES_PER_VERSION:
        raise PolishError(f"이 판은 오늘 이미 다듬기를 시도해 실패했다({len(today)}번). 승인을 요청하지 않고 다음 사이클에 다시 한다")
    ko = store.read(draft_id)["langs"].get("ko")
    if not ko:
        raise PolishError("한국어판이 없다")
    polish_model = model(config)
    entry = {"at": store._ts(), "model": polish_model, "from_hash": current}
    started = time.monotonic()
    try:
        home = agy_home()
        if not home.is_dir():
            raise PolishError(f"agy용 HOME이 없다: {home} (운영자가 로그인해야 한다, docs/engines.md P2)")
        with tempfile.TemporaryDirectory(prefix="huninn-polish-") as tmp:
            code, out, err = (runner or _run)(command(build_prompt(config, ko), polish_model), agy_env(),
                                              Path(tmp), TIMEOUT + 30)
        if code != 0:
            raise PolishError(f"agy 종료 코드 {code}: {(err or out).strip()[-300:]}")
        polished, usage_ = parse_output(out)
    except (PolishError, OSError) as e:
        kind = "timeout" if isinstance(e, PolishTimeout) else failure_kind(str(e))
        entry.update(status="failed", error=str(e), kind=kind, timed_out=kind == "timeout")
        store.record_polish(draft_id, entry)
        log.append(config, "polish_draft", "huninn", draft_id=draft_id, model=polish_model, status="failed",
                   kind=kind, error=str(e))
        _ledger(config, draft_id, polish_model, ok=False, error_kind=kind,
                ms=int((time.monotonic() - started) * 1000))
        return {"draft_id": draft_id, "status": "failed", "kind": kind, "error": str(e), "hold": True,
                "advice": ADVICE[kind],
                "next": "승인을 요청하지 않는다. 초안은 그대로 두고 다음 사이클에 다시 다듬는다. 요약에 실패 내용을 적는다"}

    _ledger(config, draft_id, polish_model, tokens=usage.agy_tokens(usage_ if isinstance(usage_, dict) else {}),
            ms=int((time.monotonic() - started) * 1000))
    polished = {k: str(polished.get(k) or "") for k in ("title", "description", "body", "changes")}
    problems = compare(ko, polished, config)
    changes = diff(ko, polished)
    path = store.draft_dir(draft_id) / POLISH_DIR / f"{current[:12]}-{len(_entries(store, draft_id)) + 1}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(polished, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    entry.update(passed=not problems, problems=problems, file=f"{POLISH_DIR}/{path.name}", usage=usage_)
    if problems:
        entry["status"] = "mismatch"
        store.record_polish(draft_id, entry)
        log.append(config, "polish_draft", "huninn", draft_id=draft_id, model=polish_model, status="mismatch",
                   problems=problems)
        hold = len(today) + 1 >= MAX_TRIES_PER_VERSION
        return {"draft_id": draft_id, "status": "mismatch", "problems": problems, "hold": hold,
                "next": ("다듬은 판이 원본과 어긋나 반영하지 않았다. " +
                         ("오늘은 승인을 요청하지 않고 다음 사이클에 다시 한다" if hold else
                          "polish_draft를 한 번 더 부른다"))}  # MAX_TRIES_PER_VERSION이 1이면 언제나 hold

    store.update_draft(draft_id, note=f"다듬기 반영({polish_model}): {polished['changes'].strip()[:300] or '변경 설명 없음'}",
                       ko={k: polished[k] for k in ("title", "description", "body")})
    entry.update(status="applied", to_hash=store.content_hash(draft_id))
    store.record_polish(draft_id, entry)
    log.append(config, "polish_draft", "huninn", draft_id=draft_id, model=polish_model, status="applied")
    return {"draft_id": draft_id, "status": "applied", "model": polish_model, "changes": polished["changes"],
            "diff": changes, "draft_status": store.status(draft_id), "hold": False,
            "next": ("반영했다. check_quality → request_approval로 간다. 이 판을 고치지 않는다. "
                     "품질 검사에 걸려 고치면 polish_draft를 다시 거친다")}


def gate(store: Store, draft_id: str) -> Optional[str]:
    """승인을 요청할 수 없으면 그 이유. 다듬기가 꺼져 있거나 지금 판이 Gemini가 다듬어 반영한 판이면 None."""
    if not enabled(store.config):
        return None
    current = store.content_hash(draft_id)
    if any(e.get("status") == "applied" and e.get("to_hash") == current for e in _entries(store, draft_id)):
        return None
    return ("나가는 글은 Gemini가 마지막으로 다듬은 판이어야 한다. polish_draft를 부른다 "
            "(반영 뒤에 고쳤다면 다시). 실패해 보류됐다면 승인을 요청하지 않는다")


def polished_by(meta: dict) -> Optional[str]:
    """발행 기록에 남길 다듬은 모델 (반영한 적이 있으면)."""
    applied = [e for e in meta.get("polish", []) if e.get("status") == "applied"]
    return applied[-1]["model"] if applied else None
