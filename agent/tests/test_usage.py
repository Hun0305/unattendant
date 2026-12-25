import csv
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from blogops import summary, sync, usage
from blogops.config import KST, Config
from helpers import make_env

# 매장 cycles.jsonl의 실제 한 줄(2026-12-01 01:41, Opus 5.5)에서 사용량만 옮겼다
OPUS_USAGE = {"inputTokens": 20, "outputTokens": 1854, "cacheReadInputTokens": 206087,
              "cacheCreationInputTokens": 15407, "thinkingTokens": 437, "cacheCreationEphemeral5mInputTokens": 0,
              "cacheCreationEphemeral1hInputTokens": 15407, "costUSD": 0.20163340000000002}
# 2026-10-12 기록처럼 5분·1시간 구분이 없는 옛 형식(Sonnet, 캐시 읽기 $0.20 시절)
OLD_SONNET_USAGE = {"inputTokens": 16, "outputTokens": 4736, "cacheReadInputTokens": 110242,
                    "cacheCreationInputTokens": 21738}  # 매장 첫 사이클(2026-10-12 19:11)
# 초안 meta.json의 polish[].usage (Carbon high, 2026-12-01)
AGY_USAGE = {"input_tokens": 12377, "output_tokens": 37751, "thinking_tokens": 35833, "cache_read_tokens": 0,
             "total_tokens": 50128}


def at(clock_day: str):
    t = datetime.fromisoformat(f"{clock_day}T14:00:00+09:00")
    return lambda: t


class PriceTest(unittest.TestCase):
    def test_price_by_date_and_effort_suffix(self):
        tokens = {"input": 1_000_000, "output": 1_000_000}
        self.assertEqual(usage.cost("google", "gemini-4-carbon-high", tokens, date(2026, 11, 30))[0], 12.0)
        usd, ref = usage.cost("google", "gemini-4-carbon-medium", tokens, date(2026, 12, 1))
        self.assertEqual((usd, ref), (24.0, "google/gemini-4-carbon@2026-12-01"))  # 12-01부터 두 배

    def test_unknown_model_or_token_kind_is_unpriced(self):
        self.assertEqual(usage.cost("google", "gemini-9", {"input": 1}, date(2026, 12, 1)), (None, None))
        usd, ref = usage.cost("google", "gemini-4-carbon", {"cache_write_1h": 5}, date(2026, 12, 1))
        self.assertIsNone(usd)  # Gemini에는 캐시 쓰기 단가가 없다
        self.assertEqual(ref, "google/gemini-4-carbon@2026-12-01")

    def test_matches_claude_code_cost(self):
        row = usage.make_row(ts="2026-12-01T01:41:52+09:00", provider="anthropic", api="claude-code",
                             purpose="cycle", model="claude-opus-5-5", billing="subscription",
                             tokens=usage.claude_tokens(OPUS_USAGE))
        self.assertAlmostEqual(row["list_usd"], OPUS_USAGE["costUSD"], places=6)
        self.assertEqual(row["billed_usd"], 0.0)  # 구독은 실제 청구가 없다

    def test_old_format_counts_cache_write_as_one_hour(self):
        tokens = usage.claude_tokens(OLD_SONNET_USAGE)
        self.assertEqual((tokens["cache_write_5m"], tokens["cache_write_1h"]), (0, 21738))
        usd, _ = usage.cost("anthropic", "claude-sonnet-5-5", tokens, date(2026, 10, 12))
        self.assertAlmostEqual(usd, 0.1563924, places=6)  # 그날 claude -p가 남긴 값
        later, ref = usage.cost("anthropic", "claude-sonnet-5-5", tokens, date(2026, 11, 1))
        self.assertLess(later, usd)  # 캐시 읽기 $0.10 행
        self.assertEqual(ref, "anthropic/claude-sonnet-5-5@2026-10-17")

    def test_agy_output_includes_thinking(self):
        tokens = usage.agy_tokens(AGY_USAGE)
        self.assertEqual((tokens["input"], tokens["output"], tokens["thinking"]), (12377, 37751, 35833))
        usd, _ = usage.cost("google", "gemini-4-carbon-high", tokens, date(2026, 12, 1))
        self.assertAlmostEqual(usd, (12377 * 4 + 37751 * 20) / 1e6, places=6)  # thinking을 두 번 세지 않는다
        cached = usage.agy_tokens({"input_tokens": 100, "output_tokens": 1, "cache_read_tokens": 40})
        self.assertEqual((cached["input"], cached["cache_read"]), (60, 40))

    def test_metered_billing_and_bad_billing(self):
        row = usage.make_row(ts="2026-12-02T14:00:00+09:00", provider="anthropic", api="claude-code",
                             purpose="cycle", model="claude-opus-5-5", billing="metered",
                             tokens={"input": 1_000_000})
        self.assertEqual((row["list_usd"], row["billed_usd"]), (4.0, 4.0))
        with self.assertRaises(ValueError):
            usage.make_row(ts="2026-12-02T14:00:00+09:00", provider="x", api="x", purpose="x", model="x",
                           billing="free-ish")

    def test_failed_call_without_tokens_costs_zero(self):
        row = usage.make_row(ts="2026-12-02T14:00:00+09:00", provider="google", api="agy", purpose="polish",
                             model="gemini-unknown", billing="subscription", ok=False, error_kind="quota")
        self.assertEqual((row["list_usd"], row["ok"], row["error_kind"]), (0.0, False, "quota"))


class NewGeminiPriceTest(unittest.TestCase):
    def test_helium_and_hydrogen_are_priced(self):
        for name in ("gemini-helium-high", "gemini-4-hydrogen-high"):
            usd, _ = usage.cost("google", name, {"input": 1_000_000, "output": 1_000_000}, date(2026, 12, 26))
            self.assertEqual(usd, 9.0)


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config, self.store = make_env(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def config_at(self, day: str) -> Config:
        return Config(root=self.config.root, site_root=self.config.site_root, clock=at(day))

    def test_helium_and_hydrogen_are_priced(self):
        for name in ("gemini-helium-high", "gemini-4-hydrogen-high"):
            usd, _ = usage.cost("google", name, {"input": 1_000_000, "output": 1_000_000}, date(2026, 12, 26))
            self.assertEqual(usd, 9.0)

    def add(self, day: str, provider="anthropic", model="claude-opus-5-5", billing="subscription", **kw):
        api = "agy" if provider == "google" else "claude-code"
        return usage.record(self.config_at(day), provider=provider, api=api, purpose=kw.pop("purpose", "cycle"),
                            model=model, billing=billing, tokens=kw.pop("tokens", {"input": 1_000_000}), **kw)

    def test_totals_by_provider(self):
        self.add("2026-12-01")
        self.add("2026-12-01", provider="google", model="gemini-4-carbon-high", tokens={"output": 100_000})
        self.add("2026-12-02", billing="metered")
        self.add("2026-12-02", model="claude-unknown")
        t = usage.totals(usage.read(self.config), date(2026, 12, 1), date(2026, 12, 3))
        self.assertEqual(t["providers"]["anthropic"]["calls"], 3)
        self.assertEqual(t["providers"]["anthropic"]["unpriced"], 1)
        self.assertEqual(t["providers"]["google"]["list_usd"], 2.0)
        self.assertEqual((t["total"]["list_usd"], t["total"]["billed_usd"]), (10.0, 4.0))
        only = usage.totals(usage.read(self.config), date(2026, 12, 2), date(2026, 12, 3))
        self.assertEqual(only["total"]["calls"], 2)

    def test_csv_has_only_finished_days_and_keeps_old_rows(self):
        path = self.config.root / "metrics" / "costs.csv"
        path.parent.mkdir()
        path.write_text(",".join(usage.CSV_FIELDS) + "\n2026-09-30,anthropic,claude-code,cycle,claude-x,"
                        "subscription,1,0,1,1,0,0,0.1,0.0,0\n", encoding="utf-8")
        self.add("2026-12-01", draft_id="20261201-secret-draft")
        self.add("2026-12-02")
        self.assertEqual(usage.write_csv(self.config_at("2026-12-02")), path)
        text = path.read_text(encoding="utf-8")
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual([r["date"] for r in rows], ["2026-09-30", "2026-12-01"])  # 오늘(12-02)은 아직 쓰지 않는다
        self.assertEqual((rows[1]["calls"], rows[1]["list_usd"], rows[1]["billed_usd"]), ("1", "4.0", "0.0"))
        self.assertNotIn("secret-draft", text)  # 미발행 초안 ID는 공개 집계에 넣지 않는다
        self.assertIsNone(usage.write_csv(self.config_at("2026-12-02")))  # 그대로면 쓰지 않는다
        self.assertEqual(usage.write_csv(self.config_at("2026-12-03")), path)
        self.assertEqual(len(list(csv.DictReader(io.StringIO(path.read_text())))), 3)

    def test_write_failure_does_not_raise(self):
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        usage.ledger_path(self.config).mkdir()  # 파일 자리에 폴더가 있어 쓸 수 없다
        row = self.add("2026-12-01")
        self.assertTrue(row["write_error"])

    def write_cycles(self, *records):
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        with open(self.config.logs_dir / "cycles.jsonl", "w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def test_backfill_is_idempotent_and_finds_drafts(self):
        draft = self.store.create_draft(slug="bench", series="ops-log",
                                        ko={"title": "t", "description": "d", "tags": [], "body": "b"})
        self.store.record_polish(draft, {"at": "2026-12-01T01:34:48+09:00", "model": "gemini-4-carbon-high",
                                         "status": "applied", "usage": AGY_USAGE})
        self.store.record_polish(draft, {"at": "2026-12-01T01:40:00+09:00", "model": "gemini-4-carbon-high",
                                         "decision": "skipped"})  # 예전 흐름의 결정 기록: 호출이 아니다
        with open(self.config.logs_dir / "2026-12-01.jsonl", "a") as f:
            f.write(json.dumps({"event": "tool_call", "cycle": "c1", "tool": "get_draft",
                                "args": {"draft_id": draft}}) + "\n")
        self.write_cycles(
            {"ts": "2026-12-01T01:41:52+09:00", "started": "2026-12-01T01:34:23+09:00", "cycle": "c1",
             "model": "claude-opus-5-5", "is_error": False, "exit_code": 0,
             "model_usage": {"claude-opus-5-5": OPUS_USAGE}},
            {"ts": "2026-10-17T14:00:10+09:00", "cycle": "c0", "model": "claude-sonnet-5-5", "is_error": True,
             "exit_code": 1, "subtype": "success", "model_usage": {}})
        self.assertEqual(usage.backfill(self.config), {"cycle": 2, "polish": 1})
        self.assertEqual(usage.backfill(self.config), {"cycle": 0, "polish": 0})
        rows = usage.read(self.config)
        self.assertEqual([r["ts"][:10] for r in rows], ["2026-10-17", "2026-12-01", "2026-12-01"])  # 시각 순
        failed = rows[0]
        self.assertEqual((failed["ok"], failed["tokens"]["input"], failed["list_usd"]), (False, 0, 0.0))
        self.assertTrue(all(r["backfilled"] for r in rows))
        costs = usage.draft_costs(self.config)
        self.assertAlmostEqual(costs[draft]["allocated_usd"], 0.2016, places=4)  # 사이클 c1이 건드린 초안
        self.assertGreater(costs[draft]["direct_usd"], 0)  # 다듬기

    def test_check_finds_mismatch(self):
        good = {"ts": "2026-12-01T01:41:52+09:00", "cycle": "c1", "model_usage": {"claude-opus-5-5": OPUS_USAGE}}
        bad = {"ts": "2026-12-01T02:00:00+09:00", "cycle": "c2",
               "model_usage": {"claude-opus-5-5": {**OPUS_USAGE, "costUSD": 1.0}}}
        failed = {"ts": "2026-12-01T03:00:00+09:00", "cycle": "c3", "is_error": True, "exit_code": 1,
                  "model_usage": {}}
        self.write_cycles(good, bad, failed)
        r = usage.check(self.config)
        self.assertEqual((r["rows"], [m["ts"] for m in r["mismatches"]]), (2, [bad["ts"]]))

    def test_week_summary_has_api_costs(self):
        self.add("2026-10-08")
        week = summary.week(self.config, self.store, "2026-10-05")
        self.assertEqual(week["api_costs"]["providers"]["anthropic"]["list_usd"], 4.0)


class SyncMetricsTest(unittest.TestCase):
    def test_commit_includes_metrics_only_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []

            def fake_git(repo, *args, **kw):
                calls.append(args)
                out = " M state/backlog.json\n" if args[0] == "status" else ""
                return subprocess.CompletedProcess(args, 0, out, "")
            (root / "state").mkdir()
            config = Config(root=root)
            with mock.patch.object(sync, "_git", side_effect=fake_git), mock.patch.object(sync, "_head",
                                                                                         return_value="a" * 40):
                sync.commit_state(config, "c1")
                self.assertEqual(calls[1], ("add", "--", "state"))
                calls.clear()
                (root / "metrics").mkdir()
                sync.commit_state(config, "c1")
                self.assertEqual(calls[1], ("add", "--", "state", "metrics"))


if __name__ == "__main__":
    unittest.main()
