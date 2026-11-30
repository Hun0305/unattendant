import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from blogops import polish, usage
from blogops.polish import PolishError
from helpers import REAL_ROOT, good_body, make_env

BODY = good_body("Pi 4에서 30건을 재 보니 5건이 무효였다. [기록](https://example.org/a) `llama-bench`를 썼다.")


class FakeAgy:
    """agy 대신 부른다. reply를 --output-format json 출력처럼 감싸 돌려준다."""

    def __init__(self, reply=None, code=0, raw=None):
        self.reply, self.code, self.raw, self.calls = reply, code, raw, []

    def __call__(self, cmd, env, cwd, timeout):
        self.calls.append({"cmd": cmd, "env": env, "cwd": cwd, "files": sorted(p.name for p in Path(cwd).iterdir())})
        if self.raw is not None:
            return self.code, self.raw, "boom"
        return self.code, json.dumps({"status": "SUCCESS", "result": json.dumps(self.reply, ensure_ascii=False),
                                      "usage": {"input_tokens": 10}}), ""


class PolishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config, self.store = make_env(self.tmp.name)
        (self.config.root / "ops" / "huninn").mkdir(parents=True, exist_ok=True)
        (self.config.root / "ops" / "huninn" / "polish-prompt.md").write_text(
            (REAL_ROOT / "ops" / "huninn" / "polish-prompt.md").read_text(encoding="utf-8"), encoding="utf-8")
        home = Path(self.tmp.name) / "huninn"
        (home / "agy").mkdir(parents=True)
        self.patch = mock.patch.dict(os.environ, {"BLOGOPS_POLISH": "agy", "HUNINN_HOME": str(home),
                                                  "DISCORD_BOT_TOKEN": "secret-should-not-leak"})
        self.patch.start()
        self.draft_id = self.store.create_draft(slug="bench", series="ops-log",
                                                ko={"title": "벤치 무효", "description": "요약", "tags": ["llm"],
                                                    "body": BODY})
        self.store.record_quality(self.draft_id, True, [])

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def reply(self, **change):
        return {"title": "30건 중 5건이 무효였던 밤", "description": "다듬은 요약",
                "body": BODY.replace("재 보니", "재어 보니"), "changes": "어미를 고쳤다", **change}

    def test_applied_and_failed_polish_are_in_ledger(self):
        agy = FakeAgy(self.reply())
        with mock.patch.dict(os.environ, {"BLOGOPS_CYCLE_ID": "cycle-x"}):
            polish.polish_draft(self.config, self.store, self.draft_id, runner=agy)
        row = usage.read(self.config)[-1]
        self.assertEqual((row["provider"], row["api"], row["purpose"], row["billing"], row["draft_id"], row["cycle"]),
                         ("google", "agy", "polish", "subscription", self.draft_id, "cycle-x"))
        self.assertEqual((row["tokens"]["input"], row["ok"]), (10, True))  # FakeAgy의 usage
        self.store.update_draft(self.draft_id, note="시험",
                               ko={"body": self.store.read(self.draft_id)["langs"]["ko"]["body"] + " 더"})
        polish.polish_draft(self.config, self.store, self.draft_id,
                            runner=lambda cmd, env, cwd, timeout: (1, "", "quota exceeded"))
        row = usage.read(self.config)[-1]
        self.assertEqual((row["ok"], row["list_usd"]), (False, 0.0))
        self.assertTrue(row["error_kind"])

    def test_passed_version_is_applied_automatically(self):
        agy = FakeAgy(self.reply())
        before = self.store.content_hash(self.draft_id)
        self.assertIsNotNone(polish.gate(self.store, self.draft_id))  # 다듬기 전에는 승인 요청 불가
        result = polish.polish_draft(self.config, self.store, self.draft_id, runner=agy)
        self.assertEqual((result["status"], result["hold"]), ("applied", False))
        call = agy.calls[0]
        self.assertEqual(call["cmd"][call["cmd"].index("--model") + 1], polish.DEFAULT_MODEL)
        self.assertIn("--sandbox", call["cmd"])
        deny = json.loads(call["cmd"][call["cmd"].index("--settings") + 1])["permissions"]["deny"]
        self.assertTrue({"command(*)", "read_file(*)", "write_file(*)"} <= set(deny))  # 툴을 모두 막는다
        self.assertEqual(call["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")
        self.assertIn("벤치 무효", call["cmd"][2])  # 초안이 프롬프트에 들어간다
        self.assertEqual(call["env"]["HOME"], str(Path(os.environ["HUNINN_HOME"]) / "agy"))
        self.assertNotIn("DISCORD_BOT_TOKEN", call["env"])  # 비밀값은 넘기지 않는다
        self.assertEqual(call["files"], [])  # 빈 폴더에서 돈다

        self.assertNotEqual(self.store.content_hash(self.draft_id), before)
        self.assertEqual(self.store.read(self.draft_id)["langs"]["ko"]["title"], "30건 중 5건이 무효였던 밤")
        self.assertEqual(self.store.status(self.draft_id), "writing")  # 품질 검사부터 다시
        self.assertIsNone(polish.gate(self.store, self.draft_id))  # 반영한 판 그대로면 승인 요청 가능
        self.assertEqual(polish.polished_by(self.store.meta(self.draft_id)), polish.DEFAULT_MODEL)
        self.assertIn("다듬기 반영", self.store.meta(self.draft_id)["revisions"][-1]["note"])
        with self.assertRaises(PolishError):  # 이미 반영한 판은 다시 보내지 않는다
            polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(self.reply()))

        # 반영 뒤 Claude가 고치면 다시 다듬어야 한다
        self.store.update_draft(self.draft_id, note="품질 수정", ko={"description": "고친 요약"})
        self.assertIsNotNone(polish.gate(self.store, self.draft_id))

    def test_changed_facts_are_not_applied_and_hold_until_next_day(self):
        bad = self.reply(body=BODY.replace("5건", "6건").replace("https://example.org/a", "https://example.org/b"),
                         title="31건의 밤")
        result = polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(bad))
        self.assertEqual((result["status"], result["hold"]), ("mismatch", True))  # 하루 한 번이라 바로 보류
        joined = " / ".join(result["problems"])
        for expect in ("숫자가 원본과 다르다", "링크", "제목·요약에 원본에 없는 숫자"):
            self.assertIn(expect, joined)
        self.assertEqual(self.store.read(self.draft_id)["langs"]["ko"]["body"].strip(), BODY.strip())
        self.assertIsNotNone(polish.gate(self.store, self.draft_id))
        with self.assertRaises(PolishError):  # 오늘은 더 하지 않는다
            polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(self.reply()))
        # 다음 날 사이클은 다시 한다
        tomorrow = self.store._now() + timedelta(days=1)
        with mock.patch.object(self.store, "_now", lambda: tomorrow):
            self.assertEqual(polish.polish_draft(self.config, self.store, self.draft_id,
                                                 runner=FakeAgy(self.reply()))["status"], "applied")

    def test_code_and_length_are_checked(self):
        result = polish.polish_draft(self.config, self.store, self.draft_id,
                                     runner=FakeAgy(self.reply(body=BODY.replace("`llama-bench`", "llama-bench"))))
        self.assertIn("인라인 코드", " ".join(result["problems"]))
        self.store.update_draft(self.draft_id, note="고침", ko={"description": "새 요약"})  # 새 판은 다시 시도할 수 있다
        result = polish.polish_draft(self.config, self.store, self.draft_id,
                                     runner=FakeAgy(self.reply(body=BODY + BODY)))
        self.assertTrue(any("길이" in p for p in result["problems"]))

    def test_old_flow_records_do_not_count_as_tries(self):
        # 2026-12-01: 예전 흐름의 proposed·skipped 기록 때문에 새 흐름의 첫 다듬기가 거부됐다
        current = self.store.content_hash(self.draft_id)
        for status in ("proposed", "skipped"):
            self.store.record_polish(self.draft_id, {"at": self.store._ts(), "model": "m", "from_hash": current,
                                                     "status": status})
        result = polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(self.reply()))
        self.assertEqual(result["status"], "applied")

    def test_diff_shows_only_truly_new_sentences(self):
        added = "이 문장은 원본에 없던 새 주장이다."
        body = BODY.replace("재 보니", "재어 보니") + "\n\n" + added
        result = polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(self.reply(body=body)))
        d = result["diff"]
        self.assertEqual(d["title"], {"before": "벤치 무효", "after": "30건 중 5건이 무효였던 밤"})
        self.assertEqual(d["body"]["added"], [added])  # 어미만 고친 문장은 added가 아니다
        self.assertEqual(d["body"]["removed"], [])
        self.assertEqual(d["body"]["unchanged"] + d["body"]["rewritten"], d["body"]["sentences_before"])

    def test_agy_failure_holds_and_is_classified(self):
        for n, (raw, kind) in enumerate((("Error: You are not logged into Antigravity.", "auth"),
                                         ("RESOURCE_EXHAUSTED: quota exceeded", "quota"))):
            self.store.update_draft(self.draft_id, note="판 바꾸기", ko={"description": f"요약 {n}"})
            result = polish.polish_draft(self.config, self.store, self.draft_id,
                                         runner=lambda c, e, w, t, raw=raw: (1, "", raw))
            self.assertEqual((result["status"], result["kind"], result["hold"]), ("failed", kind, True))
            self.assertIn("종료 코드 1", result["error"])
        self.assertIn("로그인", polish.ADVICE["auth"])
        self.assertIsNotNone(polish.gate(self.store, self.draft_id))  # 원본으로 승인을 요청하지 않는다
        self.assertIsNone(polish.polished_by(self.store.meta(self.draft_id)))

    def test_timeout_is_not_retried_the_same_day(self):
        result = polish.polish_draft(self.config, self.store, self.draft_id,
                                     runner=lambda cmd, env, cwd, timeout: (1, "", "print mode timeout exceeded"))
        self.assertEqual((result["kind"], result["hold"]), ("timeout", True))
        with self.assertRaises(PolishError):
            polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(self.reply()))

        def slow(cmd, env, cwd, timeout):
            raise polish.PolishTimeout("agy가 570초 안에 끝나지 않았다")
        self.store.update_draft(self.draft_id, note="고침", ko={"description": "새 요약"})
        self.assertEqual(polish.polish_draft(self.config, self.store, self.draft_id, runner=slow)["kind"], "timeout")
        self.assertTrue(polish._entries(self.store, self.draft_id)[-1]["timed_out"])

    def test_unknown_output_and_status_error(self):
        for raw in ("not json", json.dumps({"status": "ERROR", "error": "auth"}), json.dumps({"foo": 1})):
            with self.assertRaises(PolishError):
                polish.parse_output(raw)
        data, _ = polish.parse_output(json.dumps({"result": "```json\n" + json.dumps(self.reply()) + "\n```"}))
        self.assertEqual(data["description"], "다듬은 요약")

    def test_disabled(self):
        with mock.patch.dict(os.environ, {"BLOGOPS_POLISH": ""}):
            self.assertIsNone(polish.gate(self.store, self.draft_id))
            with self.assertRaises(PolishError):
                polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(self.reply()))

    def test_switch_is_read_from_env_file(self):
        # 사이클 유닛에는 EnvironmentFile이 없어 huninn.env에 넣은 값도 읽어야 한다
        env_file = Path(self.tmp.name) / "huninn.env"
        env_file.write_text("BLOGOPS_POLISH=agy\nBLOGOPS_POLISH_MODEL=gemini-4-carbon-high\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"BLOGOPS_POLISH": "", "BLOGOPS_ENV_FILE": str(env_file)}):
            os.environ.pop("BLOGOPS_POLISH")
            self.assertTrue(polish.enabled(self.config))
            self.assertEqual(polish.model(self.config), "gemini-4-carbon-high")
            self.assertIsNotNone(polish.gate(self.store, self.draft_id))
        with mock.patch.dict(os.environ, {"BLOGOPS_ENV_FILE": str(env_file) + ".none"}):
            os.environ.pop("BLOGOPS_POLISH")
            self.assertFalse(polish.enabled(self.config))

    def test_missing_agy_home_fails_softly(self):
        with mock.patch.dict(os.environ, {"HUNINN_HOME": str(Path(self.tmp.name) / "nowhere")}):
            result = polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(self.reply()))
        self.assertEqual(result["status"], "failed")
        self.assertIn("P2", result["error"])


if __name__ == "__main__":
    unittest.main()
