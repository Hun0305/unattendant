import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from blogops import ai_review, decisions, polish, server, usage
from helpers import REAL_ROOT, good_body, make_env

GOOD = {"topic_score": 4, "topic_reason": "사건이 있다", "title_ok": True, "title_reason": "", "unsupported_claims": []}


class FakeAgy:
    def __init__(self, reply=None, code=0, error=None):
        self.reply, self.code, self.error, self.calls = {**GOOD, **(reply or {})}, code, error, []

    def __call__(self, cmd, env, cwd, timeout):
        self.calls.append({"cmd": cmd, "env": env, "timeout": timeout})
        if self.error:
            raise self.error
        return self.code, json.dumps({"status": "SUCCESS", "structured_output": self.reply,
                                      "usage": {"input_tokens": 10, "output_tokens": 5}}), "boom"


class AiReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config, self.store = make_env(self.tmp.name)
        (self.config.root / "ops" / "huninn").mkdir(parents=True)
        (self.config.root / "ops" / "huninn" / "review-prompt.md").write_text(
            (REAL_ROOT / "ops" / "huninn" / "review-prompt.md").read_text(encoding="utf-8"), encoding="utf-8")
        (self.config.state_dir / "strategy.md").write_text(
            "# 전략\n\n## 글을 쓸 때\n\n한 가지 주제만.\n\n## 시각자료\n\n그림 규칙\n", encoding="utf-8")
        home = Path(self.tmp.name) / "huninn"
        (home / "agy").mkdir(parents=True)
        for patch in (mock.patch.dict(os.environ, {"BLOGOPS_REVIEW": "shadow", "HUNINN_HOME": str(home),
                                                   "DISCORD_BOT_TOKEN": "secret-should-not-leak"}),
                      mock.patch("blogops.records.git_log", return_value=[]),
                      mock.patch("blogops.ondemand.watcher_active", return_value=False)):
            patch.start()
            self.addCleanup(patch.stop)

    def draft(self, slug="naming", series="ops-log", body=None):
        draft_id = self.store.create_draft(slug=slug, series=series, ko={
            "title": "이름 짓기", "description": "요약", "tags": ["meta"], "body": body or good_body(slug)})
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        return draft_id

    def logged(self):
        return [json.loads(line) for p in self.config.logs_dir.glob("2026-*.jsonl")
                for line in p.read_text(encoding="utf-8").splitlines()]

    def test_records_result_without_changing_status(self):
        draft_id, agy = self.draft(), FakeAgy()
        entry = ai_review.shadow(self.config, self.store, draft_id, runner=agy)
        self.assertEqual(entry["verdict"], "pass")
        self.assertEqual(self.store.status(draft_id), "awaiting_approval")
        self.assertEqual(ai_review.reviews(self.store, draft_id)[0]["hash"], self.store.content_hash(draft_id))
        call = agy.calls[0]
        self.assertNotIn("DISCORD_BOT_TOKEN", call["env"])
        deny = json.loads(call["cmd"][call["cmd"].index("--settings") + 1])["permissions"]["deny"]
        self.assertTrue({"command(*)", "read_file(*)", "write_file(*)"} <= set(deny))
        self.assertEqual(json.loads(call["cmd"][call["cmd"].index("--json-schema") + 1]), ai_review.SCHEMA)
        self.assertIn("한 가지 주제만", call["cmd"][2])
        self.assertNotIn("그림 규칙", call["cmd"][2])
        row = usage.read(self.config)[-1]
        self.assertEqual((row["purpose"], row["ok"], row["tokens"]["input"]), ("review", True, 10))
        self.assertIsNone(ai_review.shadow(self.config, self.store, draft_id, runner=agy))  # 같은 판은 한 번만
        self.assertEqual(len(agy.calls), 1)

    def test_off_by_default(self):
        draft_id, agy = self.draft(), FakeAgy()
        with mock.patch.dict(os.environ, {"BLOGOPS_REVIEW": ""}):
            self.assertIsNone(ai_review.shadow(self.config, self.store, draft_id, runner=agy))
        self.assertEqual(agy.calls, [])

    def test_failures_never_escape(self):
        draft_id = self.draft()
        for agy in (FakeAgy(code=1), FakeAgy(error=polish.PolishTimeout("agy가 240초 안에 끝나지 않았다")),
                    FakeAgy({"topic_score": 9}), FakeAgy({"title_ok": "예"}), FakeAgy(error=RuntimeError("뜻밖"))):
            self.assertIsNone(ai_review.shadow(self.config, self.store, draft_id, runner=agy))
        self.assertEqual(ai_review.reviews(self.store, draft_id), [])
        failed = [r for r in self.logged() if r["event"] == "ai_review"]
        self.assertEqual([r["status"] for r in failed], ["failed"] * 5)
        self.assertEqual(failed[1]["kind"], "timeout")
        self.assertFalse(usage.read(self.config)[-1]["ok"])

    def test_review_yields_quota_to_polish(self):
        def ledger(**kw):
            usage.record(self.config, provider="google", api="agy", purpose="polish", model="m",
                         billing="subscription", draft_id="x", **kw)

        draft_id, agy = self.draft(), FakeAgy()
        for _ in range(ai_review.WEEKLY_CALLS - 1):
            ledger()
        self.assertIsNone(ai_review.quota_block(self.config))
        ledger()
        self.assertIsNone(ai_review.shadow(self.config, self.store, draft_id, runner=agy))
        self.assertEqual(agy.calls, [])
        self.assertEqual(self.logged()[-1]["status"], "skipped")
        self.config.clock.t += timedelta(days=8)  # 지난 호출은 세지 않는다
        self.assertIsNone(ai_review.quota_block(self.config))
        ledger(ok=False, error_kind="quota")
        self.assertIn("쿼터", ai_review.quota_block(self.config))

    def test_judge(self):
        self.assertEqual(ai_review.judge(GOOD)["verdict"], "pass")
        self.assertEqual(ai_review.judge({**GOOD, "topic_score": 3})["verdict"], "pass")
        for bad in ({"topic_score": 2}, {"title_ok": False}, {"unsupported_claims": ["운영자가 돈을 안 냈다"]}):
            self.assertEqual(ai_review.judge({**GOOD, **bad})["verdict"], "fail", bad)

    def test_later_records_stay_out_of_the_input(self):
        draft_id = self.draft()
        text = self.store.version_text(draft_id, self.store.content_hash(draft_id))
        self.store.record_decision(draft_id, "rejected", reason="재미없다")
        at = self.store.decisions(draft_id)[-1]["at"]
        payload = ai_review.build_input(self.config, self.store, draft_id, text, at)
        self.assertEqual(payload["past_rejections"], [])  # 자기 반려 사유를 미리 보지 않는다
        payload = ai_review.build_input(self.config, self.store, draft_id, text, "2027-01-01T00:00:00+09:00")
        self.assertEqual(payload["past_rejections"][0]["reason"], "재미없다")

    def test_huninn_and_request_message_do_not_see_the_verdict(self):
        draft_id = self.store.create_draft(slug="naming", series="ops-log", ko={
            "title": "이름 짓기", "description": "요약", "tags": ["meta"], "body": good_body()})
        self.store.record_quality(draft_id, True, [])
        order = []

        def request(config, store, d, **k):
            order.append("request")
            return {"draft_id": d, "warnings": []}

        with mock.patch.dict(os.environ, {"BLOGOPS_ROOT": str(self.config.root), "BLOGOPS_POLISH": ""}), \
                mock.patch("blogops.notify.request_approval", side_effect=request), \
                mock.patch("blogops.ai_review.shadow", side_effect=lambda *a, **k: order.append("review") or {"verdict": "fail"}):
            server.reset()
            self.addCleanup(server.reset)
            result = server.request_approval(draft_id=draft_id)
        self.assertEqual(order, ["request", "review"])  # 심사가 늦거나 죽어도 요청은 이미 갔다
        self.assertNotIn("verdict", json.dumps(result))

    def test_line_is_added_after_the_decision(self):
        draft_id = self.draft()
        ai_review.shadow(self.config, self.store, draft_id, runner=FakeAgy({"topic_score": 2}))
        self.store.record_approval_message(draft_id, self.store.content_hash(draft_id), 1, 2)
        decision = decisions.approve(self.config, self.store, draft_id)
        with mock.patch("blogops.notify.close_approval_message") as close:
            decisions.finish(self.config, self.store, decision)
        self.assertIn("자동 심사(시험", close.call_args.args[4])
        self.assertIn("불통과", close.call_args.args[4])

    def test_report_counts_and_gate(self):
        def case(n, score, decision, kind="content"):
            draft_id = self.draft(slug=f"post-{n}", series="pi-llm")
            ai_review.shadow(self.config, self.store, draft_id, runner=FakeAgy({"topic_score": score}))
            self.store.record_decision(draft_id, decision, reason="사유", reason_kind=kind)

        for n in range(4):
            case(n, 4, "approved")
        case(4, 4, "rejected", kind="process")  # 절차 반려는 세지 않는다
        (row,) = ai_review.report(self.store)
        self.assertEqual((row["decisions"], row["gate_3a"]), (4, False))
        case(5, 2, "approved")
        (row,) = ai_review.report(self.store)
        self.assertEqual((row["excess"], row["excess_rate"], row["gate_3a"]), (1, 0.2, True))
        case(6, 5, "rejected")
        (row,) = ai_review.report(self.store)
        self.assertEqual((row["missed"], row["gate_3a"]), (1, False))


if __name__ == "__main__":
    unittest.main()
