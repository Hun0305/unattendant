"""하루 사이클 실행 (docs/blogops.md 1절). ops/huninn/run-cycle.sh가 부른다.

claude -p를 blogops 툴만 쥐여 한 번 돌리고, 결과를 logs/cycles.jsonl에 남긴다.
- 지시: ops/huninn/prompt.md를 시스템 프롬프트로 쓴다 (Claude Code 기본 프롬프트 대신)
- 툴: ops/huninn/mcp.json을 채워 임시 파일로 넘긴다. BLOGOPS_로 시작하는 환경변수는 서버에도 넘긴다
- 비밀값: 구독 토큰(CLAUDE_CODE_OAUTH_TOKEN)만 꺼내 claude에 넘긴다. 디스코드 토큰은 서버가 직접 읽는다
- 작업 폴더: 레포 밖(~/.config/huninn/work)에서 돌려 레포의 CLAUDE.md를 읽지 않게 한다
- 동기화(blogops/sync.py): 시작에 두 레포를 pull, 끝에 state/를 Huninn 이름으로 커밋·push. 시험 실행(BLOGOPS_NO_PUBLISH)은 건너뛴다
- 실패(종료 코드, is_error, 시간 초과)는 #긴급(멘션)으로, 툴 호출 상한에 걸리면 #긴급으로 알린다
- 비용: 모델별 사용량을 API 사용 장부(logs/usage.jsonl, blogops/usage.py)에 남기고, 끝난 날의 집계를
  metrics/costs.csv로 써서 state와 같이 커밋한다 (docs/phase2.md 2절)
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import string
import subprocess
import sys
import tempfile
from pathlib import Path

from . import env, notify, sync, usage
from .config import Config, find_tool
from .env import EnvError
from .notify import NotifyError

# 지정하지 않으면 Pro 기본 모델이 쓰이고, 기본 모델은 바뀔 수 있다 (ops/README.md). HUNINN_MODEL로 바꾼다
# 2026-12-01 Sonnet 5.5 → Opus 5.5, effort high (운영자 결정, docs/engines.md 8절). HUNINN_EFFORT로 바꾼다
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# blogops 툴 하나가 오래 걸릴 수 있다(polish_draft가 agy를 기다린다, 최대 polish.TIMEOUT). claude의 MCP 툴 제한을 그보다 길게 둔다
MCP_TOOL_TIMEOUT_MS = 15 * 60 * 1000
# 시작에 받은 운영 레포가 바뀌었으면 새 코드로 다시 띄운다. 다시 뜬 프로세스는 받은 결과를 이 변수로 이어받는다
# (2026-12-01: 이미 불러온 cycle.py는 pull 뒤에도 옛 판이라, 머지 직후 첫 사이클이 옛 모델·제한으로 돌았다)
PULLED_ENV = "HUNINN_CYCLE_PULLED"
# claude_env가 구독 토큰을 넘기는 동안은 구독이다. API 키로 바꾸면(docs/phase2.md 4절 2단계) "metered"로 바꾼다
ANTHROPIC_BILLING = "subscription"
TIMEOUT = 25 * 60  # systemd 제한(30분)보다 먼저 멈춰서 기록과 알림을 남긴다
RESULT_MAX = 2000
WEEKDAYS = "월화수목금토일"


class CycleError(Exception):
    pass


def huninn_home() -> Path:
    return Path(os.environ.get("HUNINN_HOME") or Path.home() / ".config" / "huninn")


def _fill(value, mapping: dict):
    if isinstance(value, str):
        return string.Template(value).substitute(mapping)
    if isinstance(value, list):
        return [_fill(v, mapping) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, mapping) for k, v in value.items()}
    return value


def mcp_config(config: Config, cycle_id: str, model: str | None = None) -> dict:
    template = json.loads((config.root / "ops" / "huninn" / "mcp.json").read_text(encoding="utf-8"))
    data = _fill(template, {"BLOGOPS_ROOT": str(config.root)})
    server_env = data["mcpServers"]["blogops"].setdefault("env", {})
    # 시험 실행 옵션(BLOGOPS_NO_PUBLISH, BLOGOPS_SITE_DIR 등)이 서버까지 가야 한다
    server_env.update({k: v for k, v in os.environ.items() if k.startswith("BLOGOPS_")})
    server_env["BLOGOPS_CYCLE_ID"] = cycle_id
    if model:
        server_env["BLOGOPS_MODEL"] = model  # 초안 meta.json과 글 하단 발행 기록에 남는다 (docs/engines.md 3절)
    return data


def effort_setting(effort: str | None = None) -> str:
    value = effort or os.environ.get("HUNINN_EFFORT") or DEFAULT_EFFORT
    if value not in EFFORTS:
        raise CycleError(f"effort는 {', '.join(EFFORTS)} 중 하나다: {value!r}")
    return value


def command(config: Config, mcp_path: Path, model: str, effort: str = DEFAULT_EFFORT) -> list[str]:
    """ops/README.md "실행 옵션". 사용자 메시지는 stdin으로 넘긴다(--tools, --mcp-config가 값을 여러 개 받는다)."""
    binary = os.environ.get("HUNINN_CLAUDE") or find_tool("claude")
    if not binary:
        raise CycleError("claude가 없다")
    prompt = (config.root / "ops" / "huninn" / "prompt.md").read_text(encoding="utf-8")
    return [binary, "-p",
            "--model", model,
            "--effort", effort,
            "--system-prompt", prompt,
            "--tools", "",
            "--mcp-config", str(mcp_path), "--strict-mcp-config",
            "--setting-sources", "user",
            "--permission-mode", "dontAsk",
            "--no-session-persistence",
            "--output-format", "json"]


def claude_env(config: Config) -> dict:
    # 사람 세션의 Claude Code 변수와 API 키는 넘기지 않는다 (API 키가 있으면 구독 대신 쓰일 수 있다)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC_"))}
    base["CLAUDE_CODE_OAUTH_TOKEN"] = env.get(config, "CLAUDE_CODE_OAUTH_TOKEN")
    base["CLAUDE_CONFIG_DIR"] = str(huninn_home() / "claude")  # 셸에 사람용 값이 있어도 쓰지 않는다
    base["MCP_TOOL_TIMEOUT"] = str(MCP_TOOL_TIMEOUT_MS)
    return base


def user_message(cycle_id: str, now) -> str:
    lines = [f"사이클을 시작한다. 지금은 {now:%Y-%m-%d}({WEEKDAYS[now.weekday()]}) {now:%H:%M} KST이고, "
             f"사이클 ID는 {cycle_id}다. 시스템 프롬프트의 하루 순서를 따른다."]
    if os.environ.get("BLOGOPS_NO_PUBLISH"):
        lines.append("이번은 시험 실행이다. publish_post는 거부되므로 부르지 않는다. 나머지는 평소대로 한다.")
    return "\n".join(lines)


def _run(cmd: list[str], stdin: str, cwd: Path, env_vars: dict, timeout: float) -> tuple[int, str, str, bool]:
    proc = subprocess.Popen(cmd, cwd=cwd, env=env_vars, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
        return proc.returncode, out, err, False
    except subprocess.TimeoutExpired:
        for sig, wait in ((signal.SIGTERM, 15), (signal.SIGKILL, None)):  # MCP 서버까지 같이 끝낸다
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                pass
            try:
                out, err = proc.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        return proc.returncode, out, err, True


def summarize(stdout: str) -> dict:
    """claude -p --output-format json 결과에서 기록할 것만 고른다."""
    try:
        result = json.loads(stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        return {"claude_error": True, "output": stdout.strip()[-RESULT_MAX:]}
    return {"subtype": result.get("subtype"),
            "claude_error": bool(result.get("is_error")),
            "num_turns": result.get("num_turns"),
            "duration_api_ms": result.get("duration_api_ms"),
            "total_cost_usd": result.get("total_cost_usd"),
            "model_usage": result.get("modelUsage") or {},
            "permission_denials": len(result.get("permission_denials") or []),
            "result": (result.get("result") or "")[:RESULT_MAX]}


def tool_stats(config: Config, cycle_id: str, days: set[str]) -> dict:
    """서버가 남긴 logs/YYYY-MM-DD.jsonl에서 이 사이클의 툴 호출을 센다. 건드린 초안(drafts)은 비용 배분에 쓴다."""
    calls, errors, limit_hit, tools = 0, 0, False, {}
    for day in sorted(days):
        path = config.logs_dir / f"{day}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("cycle") != cycle_id:
                continue
            if rec.get("event") == "tool_call":
                calls += 1
                errors += not rec.get("ok")
                tools[rec["tool"]] = tools.get(rec["tool"], 0) + 1
            elif rec.get("event") == "tool_limit":
                limit_hit = True
    return {"tool_calls": calls, "tool_errors": errors, "tool_limit_hit": limit_hit, "tools": tools,
            "drafts": usage.cycle_drafts(config, cycle_id, days)}


def _alert(config: Config, record: dict, transport) -> None:
    if record["is_error"]:
        if record.get("error"):
            reason = record["error"]
        elif record.get("sync_error") and not (record.get("timed_out") or record.get("exit_code")
                                               or record.get("claude_error")):
            reason = record["sync_error"]
        elif record.get("timed_out"):
            reason = "시간 제한 안에 끝나지 않아 멈췄다"
        else:
            detail = (record.get("result") or record.get("output") or "").strip()[:300]
            reason = f"claude 종료 코드 {record.get('exit_code')}, {record.get('subtype') or '결과 없음'}" + \
                     (f": {detail}" if detail else "")
        level, message = "critical", f"Huninn 사이클이 실패했다 ({record['cycle']}). {reason}"
    elif record.get("tool_limit_hit"):
        level, message = "warn", (f"툴 호출 상한({config.max_tool_calls_per_cycle}회)에 걸려 사이클이 중간에 끝났다 "
                                  f"({record['cycle']})")
    else:
        return
    try:
        notify.notify_human(config, level, message, transport=transport)
    except (NotifyError, EnvError) as e:
        record["notify_error"] = str(e)


def _append(config: Config, record: dict) -> None:
    with open(config.logs_dir / "cycles.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def reexec(pulled: dict) -> None:
    """같은 PID로 새 코드를 띄운다. 잠금 파일은 exec 때 닫혀(파이썬 파일은 상속되지 않는다) 새 프로세스가 다시 잡는다."""
    os.environ[PULLED_ENV] = json.dumps(pulled)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, "-m", "blogops.cycle", *sys.argv[1:]])


def run(config: Config, *, model: str | None = None, effort: str | None = None, timeout: float = TIMEOUT,
        transport=None, restart=None) -> dict:
    config.logs_dir.mkdir(parents=True, exist_ok=True)
    with open(config.logs_dir / ".cycle.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CycleError("다른 사이클이 돌고 있다") from None
        # 반려·접기 직후 요청(ondemand.py)은 이 실행이 처리한다. 서비스의 ExecStartPre도 지우지만,
        # 유닛을 일부만 바꿔 설치해도 path 유닛이 같은 요청으로 계속 돌지 않게 여기서도 지운다
        config.cycle_request_path.unlink(missing_ok=True)
        return _run_cycle(config, model or os.environ.get("HUNINN_MODEL") or DEFAULT_MODEL,
                          effort_setting(effort), timeout, transport, restart)


def _run_cycle(config: Config, model: str, effort: str, timeout: float, transport, restart=None) -> dict:
    started = config.now()
    cycle_id = f"cycle-{started:%Y%m%dT%H%M%S}"
    record = {"cycle": cycle_id, "started": started.isoformat(timespec="seconds"), "model": model, "effort": effort,
              "dry_run": bool(os.environ.get("BLOGOPS_NO_PUBLISH")), "estimate": True, "billing": ANTHROPIC_BILLING}
    dry = record["dry_run"]
    inherited = os.environ.pop(PULLED_ENV, None)  # claude에는 넘기지 않는다
    try:
        if inherited is not None:
            record.update(pulled=json.loads(inherited), restarted=True)
        elif not dry:
            record["pulled"] = sync.pull_all(config)
            if record["pulled"].get("ops") and restart:
                restart(record["pulled"])  # 돌아오지 않는다
    except sync.SyncError as e:
        record["error"] = f"사이클을 시작하지 못했다: {e}"
    try:
        if "error" in record:
            raise CycleError(record["error"])
        workdir = huninn_home() / "work"
        workdir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="huninn-cycle-") as tmp:
            mcp_path = Path(tmp) / "mcp.json"
            mcp_path.write_text(json.dumps(mcp_config(config, cycle_id, model), ensure_ascii=False), encoding="utf-8")
            code, out, err, timed_out = _run(command(config, mcp_path, model, effort), user_message(cycle_id, started),
                                             workdir, claude_env(config), timeout)
        record.update(exit_code=code, timed_out=timed_out, **summarize(out))
        if code != 0 or timed_out or record["claude_error"]:
            record["stderr"] = err.strip()[-1000:]
    except (CycleError, EnvError, OSError) as e:
        record["error"] = str(e)
    # claude가 실패해도 이미 바꾼 state/는 커밋해야 다음 pull이 막히지 않는다 (동기화 실패로 멈춘 날은 바뀐 게 없다)
    if not dry and "pulled" in record:
        try:
            usage.write_csv(config)  # 끝난 날(어제까지)의 공개 집계. 같은 커밋에 들어간다
        except (OSError, ValueError) as e:
            record["usage_error"] = f"metrics/costs.csv를 쓰지 못했다: {e}"
        try:
            record["state_commit"] = sync.commit_state(config, cycle_id)
        except sync.SyncError as e:
            record["sync_error"] = str(e)
    ended = config.now()
    record.update(tool_stats(config, cycle_id, {started.date().isoformat(), ended.date().isoformat()}))
    record["is_error"] = bool(record.get("error") or record.get("sync_error") or record.get("timed_out")
                              or record.get("exit_code") or record.get("claude_error"))
    record = {"ts": ended.isoformat(timespec="seconds"), **record,
              "seconds": round((ended - started).total_seconds())}
    try:  # 장부 기록이 잘못돼도 사이클 기록과 알림은 남긴다
        for row in usage.cycle_rows(record):
            usage.append(config, row)
    except Exception as e:  # noqa: BLE001
        record["usage_error"] = f"사용 장부에 쓰지 못했다: {e}"
    _alert(config, record, transport)
    _append(config, record)
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run-cycle", description="Huninn 하루 사이클을 한 번 돌린다")
    parser.add_argument("--model", help=f"모델 (기본: HUNINN_MODEL, 없으면 {DEFAULT_MODEL})")
    parser.add_argument("--effort", choices=EFFORTS, help=f"effort (기본: HUNINN_EFFORT, 없으면 {DEFAULT_EFFORT})")
    parser.add_argument("--show", action="store_true", help="실행할 명령과 MCP 설정만 보여 주고 돌리지 않는다")
    args = parser.parse_args(argv)
    config = Config.from_env()
    model = args.model or os.environ.get("HUNINN_MODEL") or DEFAULT_MODEL

    if args.show:
        try:
            effort = effort_setting(args.effort)
        except CycleError as e:
            print(e, file=sys.stderr)
            return 2
        cmd = command(config, Path("<임시 폴더>/mcp.json"), model, effort)
        cmd[cmd.index("--system-prompt") + 1] = f"<ops/huninn/prompt.md {len(cmd[cmd.index('--system-prompt') + 1])}자>"
        print("작업 폴더:", huninn_home() / "work")
        print("명령:", " ".join(json.dumps(c, ensure_ascii=False) if not c or " " in c else c for c in cmd))
        print("MCP 설정:", json.dumps(mcp_config(config, "cycle-<시각>", model), ensure_ascii=False, indent=2))
        return 0

    try:
        record = run(config, model=args.model, effort=args.effort, restart=reexec)
    except CycleError as e:
        print(f"사이클을 시작하지 않았다: {e}", file=sys.stderr)
        return 2
    cost = record.get("total_cost_usd")
    print(f"{record['cycle']} {'실패' if record['is_error'] else '완료'}: {record['seconds']}초, "
          f"툴 {record['tool_calls']}회(오류 {record['tool_errors']}), 추정 비용 "
          f"{'-' if cost is None else f'${cost:.4f}'}")
    for line in (record.get("error"), record.get("sync_error"), record.get("result"), record.get("notify_error")):
        if line:
            print(line)
    return 1 if record["is_error"] else 0


if __name__ == "__main__":
    sys.exit(main())
