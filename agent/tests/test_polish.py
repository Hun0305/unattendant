import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from blogops import polish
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

    def test_proposal_then_accept(self):
        agy = FakeAgy(self.reply())
        result = polish.polish_draft(self.config, self.store, self.draft_id, runner=agy)
        self.assertEqual((result["status"], result["passed"], result["problems"]), ("proposed", True, []))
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
        self.assertIsNotNone(polish.pending(self.store, self.draft_id))  # 아직 결정 전

        before = self.store.content_hash(self.draft_id)
        decided = polish.decide_polish(self.config, self.store, self.draft_id, True, "제목이 나아졌다")
        self.assertEqual(decided["status"], "applied")
        self.assertNotEqual(self.store.content_hash(self.draft_id), before)
        self.assertEqual(self.store.read(self.draft_id)["langs"]["ko"]["title"], "30건 중 5건이 무효였던 밤")
        self.assertEqual(self.store.status(self.draft_id), "writing")  # 품질 검사부터 다시
        self.assertIsNone(polish.pending(self.store, self.draft_id))
        self.assertEqual(polish.polished_by(self.store.meta(self.draft_id)), polish.DEFAULT_MODEL)
        self.assertIn("다듬기 반영", self.store.meta(self.draft_id)["revisions"][-1]["note"])

    def test_changed_facts_are_flagged_and_cannot_be_applied(self):
        bad = self.reply(body=BODY.replace("5건", "6건").replace("https://example.org/a", "https://example.org/b"),
                         title="31건의 밤")
        result = polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(bad))
        self.assertFalse(result["passed"])
        joined = " / ".join(result["problems"])
        for expect in ("숫자가 원본과 다르다", "링크", "제목·요약에 원본에 없는 숫자"):
            self.assertIn(expect, joined)
        with self.assertRaises(PolishError):
            polish.decide_polish(self.config, self.store, self.draft_id, True, "그래도")
        polish.decide_polish(self.config, self.store, self.draft_id, False, "숫자가 바뀌었다")
        self.assertIsNone(polish.pending(self.store, self.draft_id))
        self.assertEqual(self.store.read(self.draft_id)["langs"]["ko"]["body"].strip(), BODY.strip())

    def test_code_and_length_are_checked(self):
        result = polish.polish_draft(self.config, self.store, self.draft_id,
                                     runner=FakeAgy(self.reply(body=BODY.replace("`llama-bench`", "llama-bench"))))
        self.assertIn("인라인 코드", " ".join(result["problems"]))
        result = polish.polish_draft(self.config, self.store, self.draft_id,
                                     runner=FakeAgy(self.reply(body=BODY + BODY)))
        self.assertTrue(any("길이" in p for p in result["problems"]))
        with self.assertRaises(PolishError):  # 같은 판은 두 번까지만 agy에 넘긴다
            polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(self.reply()))

    def test_agy_failure_is_a_decision(self):
        result = polish.polish_draft(self.config, self.store, self.draft_id, runner=FakeAgy(code=1, raw="quota"))
        self.assertEqual(result["status"], "failed")
        self.assertIn("종료 코드 1", result["error"])
        self.assertIsNone(polish.pending(self.store, self.draft_id))  # 원본으로 승인 요청을 이어간다
        self.assertIsNone(polish.polished_by(self.store.meta(self.draft_id)))

    def test_unknown_output_and_status_error(self):
        for raw in ("not json", json.dumps({"status": "ERROR", "error": "auth"}), json.dumps({"foo": 1})):
            with self.assertRaises(PolishError):
                polish.parse_output(raw)
        data, _ = polish.parse_output(json.dumps({"result": "```json\n" + json.dumps(self.reply()) + "\n```"}))
        self.assertEqual(data["description"], "다듬은 요약")

    def test_edit_after_decision_does_not_need_new_polish_but_rejection_does(self):
        polish.decide_polish(self.config, self.store, self.draft_id, False, "원본이 낫다")
        self.store.update_draft(self.draft_id, note="오타", ko={"description": "고친 요약"})
        self.assertIsNone(polish.pending(self.store, self.draft_id))
        self.store.record_quality(self.draft_id, True, [])
        self.store.record_approval_request(self.draft_id)
        self.store.record_decision(self.draft_id, "rejected", reason="다시")
        self.assertIsNotNone(polish.pending(self.store, self.draft_id))

    def test_disabled(self):
        with mock.patch.dict(os.environ, {"BLOGOPS_POLISH": ""}):
            self.assertIsNone(polish.pending(self.store, self.draft_id))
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
            self.assertIsNotNone(polish.pending(self.store, self.draft_id))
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
