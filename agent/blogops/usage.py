"""API 사용 장부 (docs/phase2.md 2절).

외부 API를 부를 때마다 logs/usage.jsonl(비공개)에 한 줄씩 남긴다. 공급자·API·용도·모델·청구 방식·토큰과,
가격표(pricing.toml)로 계산한 정가(list_usd)와 실제 청구액(billed_usd)을 함께 적는다.
- 구독(subscription)은 실제 추가 지출이 0이다. 정가는 종량으로 바꾸면 얼마인지 보려고 계산해 둔다
- 가격표에 없는 모델이면 list_usd를 None으로 둔다(0으로 적지 않는다)
- 하루 집계는 운영 레포 metrics/costs.csv(공개)에 쓴다. 미발행 초안 ID는 넣지 않는다

사람용: python -m blogops.usage {show,check,backfill,csv}
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import tomllib
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

from .config import KST, Config

LEDGER = "usage.jsonl"
PRICING = Path(__file__).with_name("pricing.toml")
TOKEN_KEYS = ("input", "output", "thinking", "cache_read", "cache_write_5m", "cache_write_1h")
PRICED = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")  # thinking은 output 안에 들어 있다
BILLINGS = ("subscription", "metered", "free")
EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")
CSV_FIELDS = ("date", "provider", "api", "purpose", "model", "billing", "calls", "failed",
              "input", "output", "cache_read", "cache_write", "list_usd", "billed_usd", "unpriced")
CHECK_TOLERANCE = 1e-6  # claude -p 계산값과의 차이 허용 (달러)


# ── 가격 ─────────────────────────────────────────────

@lru_cache(maxsize=4)
def load_prices(path: Path = PRICING) -> tuple[dict, ...]:
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    rows = []
    for p in data.get("price", []):
        p = dict(p)
        p["from"] = date.fromisoformat(str(p["from"]))
        rows.append(p)
    return tuple(rows)


def price_model(model: str) -> str:
    """agy는 effort를 모델 이름에 붙인다(gemini-4-carbon-high). 가격은 effort와 상관없다."""
    return EFFORT_SUFFIX.sub("", model or "")


def find_price(provider: str, model: str, day: date, prices: Optional[Iterable[dict]] = None) -> Optional[dict]:
    name = price_model(model)
    found = [p for p in (prices if prices is not None else load_prices())
             if p["provider"] == provider and p["model"] == name and p["from"] <= day]
    return max(found, key=lambda p: p["from"]) if found else None


def cost(provider: str, model: str, tokens: dict, day: date,
         prices: Optional[Iterable[dict]] = None) -> tuple[Optional[float], Optional[str]]:
    """(정가 USD, 가격 출처). 모델이나 토큰 종류의 단가가 없으면 (None, …)."""
    p = find_price(provider, model, day, prices)
    if p is None:
        return None, None
    ref = f"{provider}/{p['model']}@{p['from'].isoformat()}"
    total = 0.0
    for key in PRICED:
        n = tokens.get(key) or 0
        if not n:
            continue
        if key not in p:
            return None, ref
        total += n * p[key]
    return round(total / 1_000_000, 6), ref


# ── 공급자별 토큰 변환 ───────────────────────────────

def claude_tokens(u: dict) -> dict:
    """claude -p --output-format json의 modelUsage 한 항목. inputTokens는 캐시를 뺀 입력이다.
    5분·1시간 캐시 쓰기 구분이 없던 기록(2026-10-16까지)은 1시간으로 본다(구독의 Claude Code는 1시간 캐시를 쓴다)."""
    w5, w1 = u.get("cacheCreationEphemeral5mInputTokens"), u.get("cacheCreationEphemeral1hInputTokens")
    if w5 is None and w1 is None:
        w5, w1 = 0, u.get("cacheCreationInputTokens") or 0
    return {"input": u.get("inputTokens") or 0, "output": u.get("outputTokens") or 0,
            "thinking": u.get("thinkingTokens") or 0, "cache_read": u.get("cacheReadInputTokens") or 0,
            "cache_write_5m": w5 or 0, "cache_write_1h": w1 or 0}


def agy_tokens(u: dict) -> dict:
    """agy --output-format json의 usage. output_tokens에 thinking이 들어 있다(total = input + output).
    input_tokens에 캐시 읽기가 들어 있다고 보고(Gemini API의 promptTokenCount와 같은 정의) 뺀다.
    지금까지 cache_read는 늘 0이라 이 가정은 아직 확인되지 않았다."""
    cache = u.get("cache_read_tokens") or 0
    return {"input": max((u.get("input_tokens") or 0) - cache, 0), "output": u.get("output_tokens") or 0,
            "thinking": u.get("thinking_tokens") or 0, "cache_read": cache,
            "cache_write_5m": 0, "cache_write_1h": 0}


# ── 기록 ─────────────────────────────────────────────

def ledger_path(config: Config) -> Path:
    return config.logs_dir / LEDGER


def _day(ts: str) -> date:
    return datetime.fromisoformat(ts).astimezone(KST).date()


def make_row(*, ts: str, provider: str, api: str, purpose: str, model: str, billing: str,
             tokens: Optional[dict] = None, cycle: Optional[str] = None, draft_id: Optional[str] = None,
             drafts: Optional[list] = None, reported_usd: Optional[float] = None, ok: bool = True,
             error_kind: Optional[str] = None, ms: Optional[int] = None, backfilled: bool = False,
             prices: Optional[Iterable[dict]] = None) -> dict:
    if billing not in BILLINGS:
        raise ValueError(f"billing은 {BILLINGS} 중 하나다: {billing!r}")
    tokens = {k: int((tokens or {}).get(k) or 0) for k in TOKEN_KEYS}
    list_usd, ref = cost(provider, model, tokens, _day(ts), prices)
    if not any(tokens.values()):
        list_usd = 0.0  # 토큰이 없는 호출(실패, 무료 API)은 가격표와 상관없이 0
    billed = (list_usd if billing == "metered" else 0.0)
    row = {"ts": ts, "cycle": cycle, "provider": provider, "api": api, "purpose": purpose, "model": model,
           "billing": billing, "draft_id": draft_id, "tokens": tokens, "list_usd": list_usd, "billed_usd": billed,
           "price_ref": ref, "ok": ok, "error_kind": error_kind, "ms": ms}
    if drafts:
        row["drafts"] = sorted(drafts)
    if reported_usd is not None:
        row["reported_usd"] = round(reported_usd, 6)
    if backfilled:
        row["backfilled"] = True
    return row


def append(config: Config, row: dict) -> bool:
    """장부에 한 줄. 기록에 실패해도 API 호출 결과를 망치지 않게 예외를 올리지 않는다."""
    try:
        config.logs_dir.mkdir(parents=True, exist_ok=True)
        with open(ledger_path(config), "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def record(config: Config, **kw) -> dict:
    kw.setdefault("ts", config.now().isoformat(timespec="seconds"))
    row = make_row(**kw)
    if not append(config, row):
        row["write_error"] = True
    return row


def read(config: Config) -> list[dict]:
    path = ledger_path(config)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


# ── 집계 ─────────────────────────────────────────────

def _blank() -> dict:
    return {"calls": 0, "failed": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
            "list_usd": 0.0, "billed_usd": 0.0, "unpriced": 0}


def _add(agg: dict, row: dict) -> None:
    t = row.get("tokens") or {}
    agg["calls"] += 1
    agg["failed"] += not row.get("ok", True)
    for k in ("input", "output", "cache_read"):
        agg[k] += t.get(k, 0)
    agg["cache_write"] += t.get("cache_write_5m", 0) + t.get("cache_write_1h", 0)
    if row.get("list_usd") is None:
        agg["unpriced"] += 1
    else:
        agg["list_usd"] += row["list_usd"]
    agg["billed_usd"] += row.get("billed_usd") or 0.0


def _round(agg: dict) -> dict:
    return {**agg, "list_usd": round(agg["list_usd"], 4), "billed_usd": round(agg["billed_usd"], 4)}


def totals(rows: Iterable[dict], start: Optional[date] = None, end: Optional[date] = None) -> dict:
    """[start, end) 기간의 공급자별 합계와 전체 합계. 주간 보고서와 하루 요약이 쓴다."""
    by: dict[str, dict] = {}
    total = _blank()
    for row in rows:
        day = _day(row["ts"])
        if (start and day < start) or (end and day >= end):
            continue
        _add(by.setdefault(row["provider"], _blank()), row)
        _add(total, row)
    return {"providers": {k: _round(v) for k, v in sorted(by.items())}, "total": _round(total)}


def daily_rows(rows: Iterable[dict], before: date) -> dict[tuple, dict]:
    out: dict[tuple, dict] = {}
    for row in rows:
        day = _day(row["ts"])
        if day >= before:
            continue
        key = (day.isoformat(), row["provider"], row["api"], row["purpose"], row["model"], row["billing"])
        _add(out.setdefault(key, _blank()), row)
    return out


def write_csv(config: Config, path: Optional[Path] = None) -> Optional[Path]:
    """끝난 날(오늘 전)만 metrics/costs.csv에 쓴다. 장부에 없는 날의 기존 행은 남긴다(장부를 회전·압축해도
    공개 집계가 사라지지 않게). 내용이 같으면 쓰지 않고 None."""
    path = path or config.root / "metrics" / "costs.csv"
    fresh = daily_rows(read(config), config.now().date())
    days = {k[0] for k in fresh}
    kept = []
    if path.exists():
        kept = [r for r in csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))) if r["date"] not in days]
    lines = kept + [dict(zip(CSV_FIELDS[:6], k), **{f: v for f, v in _round(agg).items()})
                    for k, agg in fresh.items()]
    lines.sort(key=lambda r: tuple(str(r[f]) for f in CSV_FIELDS[:6]))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(lines)
    text = buf.getvalue()
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return None
    if not lines and not path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ── 기존 기록 옮기기와 대조 ──────────────────────────

def cycle_rows(record: dict, backfilled: bool = False) -> list[dict]:
    """cycles.jsonl 한 줄 → 모델마다 장부 한 줄. 구독 기간 기록이라 billing은 cycle.py가 정한 값(없으면 구독)."""
    rows = []
    for model, u in (record.get("model_usage") or {}).items():
        rows.append(make_row(ts=record["ts"], provider="anthropic", api="claude-code", purpose="cycle",
                             model=model, billing=record.get("billing") or "subscription", tokens=claude_tokens(u),
                             cycle=record.get("cycle"), drafts=record.get("drafts"),
                             reported_usd=u.get("costUSD"), ok=not record.get("is_error"),
                             ms=record.get("duration_api_ms"), backfilled=backfilled))
    if not rows and record.get("is_error") and "exit_code" in record:
        # claude를 띄웠지만 사용량이 없다(인증·한도 오류 등). 공급자별 실패 수에 들어가게 토큰 0으로 남긴다
        rows.append(make_row(ts=record["ts"], provider="anthropic", api="claude-code", purpose="cycle",
                             model=record.get("model") or "", billing=record.get("billing") or "subscription",
                             cycle=record.get("cycle"), ok=False, error_kind=record.get("subtype") or "error",
                             backfilled=backfilled))
    return rows


def _polish_rows(draft_id: str, meta: dict) -> list[dict]:
    rows = []
    for e in meta.get("polish") or []:
        if "usage" not in e and e.get("status") != "failed":
            continue  # 예전 흐름의 결정 기록(반영·건너뜀) 등 agy 호출이 아닌 항목
        rows.append(make_row(ts=e["at"], provider="google", api="agy", purpose="polish", model=e.get("model") or "",
                             billing="subscription", tokens=agy_tokens(e.get("usage") or {}), draft_id=draft_id,
                             ok=e.get("status") != "failed", error_kind=e.get("kind"), backfilled=True))
    return rows


def cycle_drafts(config: Config, cycle_id: str, days: Iterable[str]) -> list[str]:
    """그 사이클이 툴로 건드린 초안 ID (logs/YYYY-MM-DD.jsonl). add_english의 slug는 발행된 초안으로 바꾼다."""
    drafts, slugs = set(), set()
    for day in sorted(set(days)):
        path = config.logs_dir / f"{day}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("cycle") != cycle_id or rec.get("event") != "tool_call":
                continue
            args = rec.get("args") if isinstance(rec.get("args"), dict) else {}
            if isinstance(args.get("draft_id"), str):
                drafts.add(args["draft_id"])
            if isinstance(args.get("slug"), str):
                slugs.add(args["slug"])
    if slugs and config.drafts_dir.exists():
        for meta_path in config.drafts_dir.glob("*/meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if slug_of(meta) in slugs:
                drafts.add(meta_path.parent.name)
    return sorted(drafts)


def backfill(config: Config) -> dict:
    """장부가 생기기 전 기록(cycles.jsonl, 초안 meta.json의 polish)을 장부로 옮긴다. 이미 옮긴 것은 건너뛴다."""
    have = {(r.get("cycle"), r.get("draft_id"), r["purpose"], r["model"], r["ts"]) for r in read(config)}
    added = {"cycle": 0, "polish": 0}
    candidates = []
    cycles = config.logs_dir / "cycles.jsonl"
    if cycles.exists():
        for line in cycles.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
                if "drafts" not in record and record.get("cycle"):
                    days = {record[k][:10] for k in ("started", "ts") if record.get(k)}
                    record["drafts"] = cycle_drafts(config, record["cycle"], days)
                candidates += [("cycle", r) for r in cycle_rows(record, backfilled=True)]
            except (ValueError, KeyError):
                continue
    if config.drafts_dir.exists():
        for meta_path in sorted(config.drafts_dir.glob("*/meta.json")):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            candidates += [("polish", r) for r in _polish_rows(meta_path.parent.name, meta)]
    for kind, row in sorted(candidates, key=lambda c: datetime.fromisoformat(c[1]["ts"])):
        key = (row.get("cycle"), row.get("draft_id"), row["purpose"], row["model"], row["ts"])
        if key in have:
            continue
        append(config, row)
        have.add(key)
        added[kind] += 1
    return added


def check(config: Config) -> dict:
    """cycles.jsonl의 claude -p 계산값(costUSD)을 가격표로 다시 계산해 대조한다. 가격표가 맞는지 보는 시험."""
    rows, mismatches = 0, []
    cycles = config.logs_dir / "cycles.jsonl"
    for line in (cycles.read_text(encoding="utf-8").splitlines() if cycles.exists() else []):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        for row in cycle_rows(record):
            if "reported_usd" not in row:
                continue  # 사용량이 없는 실패 사이클
            rows += 1
            if row["list_usd"] is None or abs(row["list_usd"] - row["reported_usd"]) > CHECK_TOLERANCE:
                mismatches.append({"ts": row["ts"], "model": row["model"], "ours": row["list_usd"],
                                   "claude": row["reported_usd"], "price_ref": row["price_ref"]})
    return {"rows": rows, "mismatches": mismatches}


# ── 글당 비용 (docs/phase2.md 2.4) ──────────────────

def slug_of(meta: dict) -> Optional[str]:
    url = (meta.get("published") or {}).get("url") or ""
    m = re.search(r"/posts/([^/]+)/?$", url)
    return m.group(1) if m else None


def draft_costs(config: Config, rows: Optional[list[dict]] = None) -> dict[str, dict]:
    """초안별 정가 합계. 초안을 받아 한 호출(다듬기 등)은 그대로, 사이클 비용은 그 사이클이 건드린 초안에 똑같이
    나눈다. 건드린 초안이 없는 사이클은 '_overhead'."""
    out: dict[str, dict] = {}
    for row in rows if rows is not None else read(config):
        usd = row.get("list_usd") or 0.0
        if row.get("draft_id"):
            targets = [row["draft_id"]]
        elif row.get("drafts"):
            targets = row["drafts"]
        else:
            targets = ["_overhead"]
        share = usd / len(targets)
        for d in targets:
            agg = out.setdefault(d, {"list_usd": 0.0, "direct_usd": 0.0, "allocated_usd": 0.0})
            agg["list_usd"] += share
            agg["direct_usd" if row.get("draft_id") else "allocated_usd"] += share
    return {d: {k: round(v, 4) for k, v in agg.items()} for d, agg in sorted(out.items())}


# ── 사람용 명령 ──────────────────────────────────────

def _fmt(agg: dict) -> str:
    unpriced = f", 가격 미등록 {agg['unpriced']}건" if agg["unpriced"] else ""
    return (f"{agg['calls']}회(실패 {agg['failed']}), 정가 ${agg['list_usd']:.4f}, "
            f"실제 ${agg['billed_usd']:.4f}{unpriced}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blogops.usage", description="API 사용 장부 (docs/phase2.md 2절)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    show = sub.add_parser("show", help="기간별 공급자 합계")
    show.add_argument("--days", type=int, default=30)
    sub.add_parser("check", help="가격표로 claude -p 계산값을 다시 계산해 대조")
    sub.add_parser("backfill", help="cycles.jsonl과 초안의 다듬기 기록을 장부로 옮김 (여러 번 돌려도 같다)")
    sub.add_parser("csv", help="metrics/costs.csv를 다시 씀 (끝난 날만)")
    sub.add_parser("drafts", help="초안별 정가 합계")
    args = parser.parse_args(argv)
    config = Config.from_env()

    if args.cmd == "show":
        end = config.now().date() + timedelta(days=1)
        t = totals(read(config), end - timedelta(days=args.days), end)
        print(f"최근 {args.days}일: {_fmt(t['total'])}")
        for name, agg in t["providers"].items():
            print(f"  {name}: {_fmt(agg)}")
    elif args.cmd == "check":
        r = check(config)
        print(f"claude -p 기록 {r['rows']}건 중 불일치 {len(r['mismatches'])}건")
        for m in r["mismatches"]:
            print(f"  {m['ts']} {m['model']}: 가격표 {m['ours']} / claude {m['claude']} ({m['price_ref']})")
        return 1 if r["mismatches"] else 0
    elif args.cmd == "backfill":
        added = backfill(config)
        print(f"옮김: 사이클 {added['cycle']}줄, 다듬기 {added['polish']}줄 → {ledger_path(config)}")
    elif args.cmd == "csv":
        path = write_csv(config)
        print(f"썼다: {path}" if path else "바뀐 것 없음")
    elif args.cmd == "drafts":
        for d, agg in draft_costs(config).items():
            print(f"{d}: ${agg['list_usd']:.4f} (직접 ${agg['direct_usd']:.4f}, 사이클 배분 ${agg['allocated_usd']:.4f})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
