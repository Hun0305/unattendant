"""초안 다듬기: Claude가 쓴 한국어 초안을 agy(Gemini)로 다듬는다 (docs/blogops.md 13절, docs/engines.md 8절).

흐름 (한 초안에 대해)
1. polish_draft: 한국어판 제목·요약·본문을 agy에 넘겨 다듬은 판을 받는다. 받은 판을 원본과 대조해
   (숫자, 링크, 코드, 그림, 분량) 어긋나면 problems로 돌려준다. 받은 판은 초안 폴더 polish/에 남긴다.
2. decide_polish: Huninn(Claude)이 받은 판을 읽고 반영(accept)하거나 사유를 달아 건너뛴다(skip).
   반영하면 update_draft와 같은 경로로 고쳐지므로 품질 검사부터 다시 한다.
3. 다듬기를 켜 둔 동안(BLOGOPS_POLISH=agy)에는 승인 요청 전에 이 결정(반영·건너뜀·agy 실패)이
   마지막 반려 뒤에 하나는 있어야 한다. agy가 실패하면(쿼터·인증) 원본으로 승인을 요청할 수 있다.

agy는 글만 받아 글만 돌려주는 용도다. blogops 툴을 주지 않고, 빈 임시 폴더에서, Huninn 전용 HOME으로,
비밀값이 없는 환경변수로 돌린다. 기본 도구를 끄는 방법은 docs/engines.md 6절 시험(T3·T4)으로 확인한다.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Callable, Optional

from . import env, log, quality
from .config import Config, find_tool
from .store import Store, StoreError

DEFAULT_MODEL = "gemini-4-carbon-medium"  # BLOGOPS_POLISH_MODEL로 바꾼다 (agy models)
TIMEOUT = 5 * 60  # agy --print-timeout. cycle.py의 MCP 툴 제한(6분)보다 짧다
MAX_TRIES_PER_VERSION = 2  # 같은 판을 agy에 넘기는 횟수 (쿼터를 아낀다)
LENGTH_RANGE = (0.7, 1.3)  # 다듬은 본문 길이 / 원본 길이
POLISH_DIR = "polish"  # 초안 폴더 아래. 하위 폴더라 해시·발행 복사에 들어가지 않는다
DECIDED = ("applied", "skipped", "failed")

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

def command(prompt: str, polish_model: str) -> list[str]:
    binary = os.environ.get("HUNINN_AGY") or find_tool("agy")
    if not binary:
        raise PolishError("agy가 없다")
    return [binary, "-p", prompt,
            "--model", polish_model,
            "--output-format", "json",
            "--json-schema", json.dumps(SCHEMA),
            "--print-timeout", f"{TIMEOUT}s",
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
        raise PolishError(f"agy가 {int(timeout)}초 안에 끝나지 않았다") from None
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
    usage = outer.get("usage") or {}
    for key in ("structured_output", "result", "response", "text", "output"):
        value = outer.get(key)
        if isinstance(value, dict) and "body" in value:
            return value, usage
        if isinstance(value, str) and value.strip():
            try:
                return _json_text(value), usage
            except ValueError:
                continue
    raise PolishError(f"agy 출력에서 다듬은 글을 찾지 못했다 (필드: {sorted(outer)})")


def build_prompt(config: Config, draft: dict) -> str:
    instructions = (config.root / "ops" / "huninn" / "polish-prompt.md").read_text(encoding="utf-8")
    payload = {"title": draft["title"], "description": draft["description"], "body": draft["body"]}
    return f"{instructions}\n\n## 다듬을 초안 (JSON)\n\n{json.dumps(payload, ensure_ascii=False)}\n"


# ── 툴 ───────────────────────────────────────────────

def _entries(store: Store, draft_id: str) -> list[dict]:
    return store.meta(draft_id).get("polish", [])


def polish_draft(config: Config, store: Store, draft_id: str, runner: Optional[Runner] = None) -> dict:
    if not enabled(config):
        raise PolishError("다듬기가 꺼져 있다 (BLOGOPS_POLISH). 바로 품질 검사와 승인 요청으로 간다")
    status = store.status(draft_id)
    if status in ("awaiting_approval", "approved", "held", "published"):
        raise PolishError(f"다듬을 수 없는 상태다: {status}")
    current = store.content_hash(draft_id)
    tries = sum(e.get("from_hash") == current for e in _entries(store, draft_id))
    if tries >= MAX_TRIES_PER_VERSION:
        raise PolishError(f"이 판은 이미 {tries}번 다듬기를 시도했다. decide_polish로 건너뛰고 원본으로 간다")
    ko = store.read(draft_id)["langs"].get("ko")
    if not ko:
        raise PolishError("한국어판이 없다")
    polish_model = model(config)
    entry = {"at": store._ts(), "model": polish_model, "from_hash": current}
    try:
        home = agy_home()
        if not home.is_dir():
            raise PolishError(f"agy용 HOME이 없다: {home} (운영자가 로그인해야 한다, docs/engines.md P2)")
        with tempfile.TemporaryDirectory(prefix="huninn-polish-") as tmp:
            code, out, err = (runner or _run)(command(build_prompt(config, ko), polish_model), agy_env(),
                                              Path(tmp), TIMEOUT + 30)
        if code != 0:
            raise PolishError(f"agy 종료 코드 {code}: {(err or out).strip()[-300:]}")
        polished, usage = parse_output(out)
    except (PolishError, OSError) as e:
        # agy 쪽 실패(쿼터·인증·형식)는 결정으로 남긴다. 원본으로 승인을 요청할 수 있다
        entry.update(status="failed", error=str(e))
        store.record_polish(draft_id, entry)
        log.append(config, "polish_draft", "huninn", draft_id=draft_id, model=polish_model, status="failed",
                   error=str(e))
        return {"draft_id": draft_id, "status": "failed", "error": str(e),
                "next": "agy가 실패했다. 원본 그대로 품질 검사와 승인 요청을 이어간다. 실패 내용을 요약에 적는다"}

    polished = {k: str(polished.get(k) or "") for k in ("title", "description", "body", "changes")}
    problems = compare(ko, polished, config)
    path = store.draft_dir(draft_id) / POLISH_DIR / f"{current[:12]}-{len(_entries(store, draft_id)) + 1}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(polished, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    entry.update(status="proposed", passed=not problems, problems=problems, file=f"{POLISH_DIR}/{path.name}",
                 usage=usage)
    store.record_polish(draft_id, entry)
    log.append(config, "polish_draft", "huninn", draft_id=draft_id, model=polish_model, status="proposed",
               passed=not problems, problems=problems)
    return {"draft_id": draft_id, "status": "proposed", "model": polish_model, "passed": not problems,
            "problems": problems, "changes": polished["changes"],
            "polished": {k: polished[k] for k in ("title", "description", "body")},
            "next": ("읽고 decide_polish로 반영하거나 사유를 달아 건너뛴다" if not problems else
                     "원본과 어긋난 곳이 있어 그대로는 반영할 수 없다. 한 번 더 polish_draft를 부르거나 건너뛴다")}


def decide_polish(config: Config, store: Store, draft_id: str, accept: bool, note: str) -> dict:
    if not (note or "").strip():
        raise PolishError("note가 필요하다: 반영하면 무엇이 나아졌는지, 건너뛰면 왜인지")
    entries = _entries(store, draft_id)
    current = store.content_hash(draft_id)
    last = entries[-1] if entries else None
    if accept:
        if not last or last.get("status") != "proposed":
            raise PolishError("반영할 다듬은 판이 없다. polish_draft부터 부른다")
        if last["from_hash"] != current:
            raise PolishError("다듬은 뒤에 초안이 바뀌었다. polish_draft를 다시 부르거나 건너뛴다")
        if not last.get("passed"):
            raise PolishError("원본과 어긋난 다듬은 판은 반영하지 않는다: " + " / ".join(last.get("problems") or []))
        polished = json.loads((store.draft_dir(draft_id) / last["file"]).read_text(encoding="utf-8"))
        store.update_draft(draft_id, note=f"다듬기 반영({last['model']}): {note.strip()}",
                           ko={k: polished[k] for k in ("title", "description", "body")})
        decided = {"status": "applied", "to_hash": store.content_hash(draft_id)}
    else:
        decided = {"status": "skipped"}
    record = {"at": store._ts(), "model": last["model"] if last else model(config),
              "from_hash": current, "note": note.strip(), **decided}
    store.record_polish(draft_id, record)
    log.append(config, "decide_polish", "huninn", draft_id=draft_id, accept=accept, note=note.strip())
    return {"draft_id": draft_id, "status": record["status"], "draft_status": store.status(draft_id),
            "next": "check_quality부터 다시 한다" if accept else "원본 그대로 check_quality·request_approval로 간다"}


def pending(store: Store, draft_id: str) -> Optional[str]:
    """승인 요청 전에 다듬기 결정이 빠졌으면 그 이유. 다듬기가 꺼져 있거나 결정이 있으면 None.
    결정은 마지막 반려 뒤의 것만 센다(반려 뒤 고친 판은 다시 다듬는다). 결정 뒤에 Huninn이 고친 것은 괜찮다."""
    if not enabled(store.config):
        return None
    meta = store.meta(draft_id)
    rejections = [d["at"] for d in store.decisions(draft_id) if d["decision"] == "rejected"]
    since = max(rejections) if rejections else ""
    if any(e.get("status") in DECIDED and e["at"] >= since for e in meta.get("polish", [])):
        return None
    return "승인 요청 전에 polish_draft로 다듬고 decide_polish로 반영하거나 건너뛴다 (agy가 실패했으면 그대로 간다)"


def polished_by(meta: dict) -> Optional[str]:
    """발행 기록에 남길 다듬은 모델 (반영한 적이 있으면)."""
    applied = [e for e in meta.get("polish", []) if e.get("status") == "applied"]
    return applied[-1]["model"] if applied else None
