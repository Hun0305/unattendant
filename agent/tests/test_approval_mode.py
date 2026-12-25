import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from blogops import ai_review, approval_mode, decisions, preview
from blogops.store import StoreError
from helpers import REAL_ROOT, good_body, make_env
from test_ai_review import FakeAgy

FAKE_ENV = ("DISCORD_BOT_TOKEN=t\nDISCORD_CH_APPROVAL=102\nDISCORD_CH_URGENT=101\nDISCORD_CH_DAILY=103\n"
            "DISCORD_OWNER_ID=222\n")
FAIL = {"topic_score": 1}


def active(unit):
    return "active"


class ApprovalModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config, self.store = make_env(self.tmp.name)
        huninn = self.config.root / "ops" / "huninn"
        huninn.mkdir(parents=True)
        (huninn / "review-prompt.md").write_text("심사", encoding="utf-8")
        (self.config.state_dir / "strategy.md").write_text("# 전략\n", encoding="utf-8")
        self.set_mode("veto")
        home = Path(self.tmp.name) / "huninn"
        (home / "agy").mkdir(parents=True)
        env_file = Path(self.tmp.name) / "huninn.env"
        env_file.write_text(FAKE_ENV, encoding="utf-8")
        for patch in (mock.patch.dict(os.environ, {"BLOGOPS_REVIEW": "shadow", "BLOGOPS_POLISH": "",
                                                   "HUNINN_HOME": str(home), "BLOGOPS_ENV_FILE": str(env_file)}),
                      mock.patch("blogops.records.git_log", return_value=[]),
                      mock.patch("blogops.ondemand.watcher_active", return_value=False)):
            patch.start()
            self.addCleanup(patch.stop)
        self.sent, self.http = [], 200

    def set_mode(self, mode):
        approval_mode.config_path(self.config).write_text(json.dumps({"ops-log": mode}), encoding="utf-8")

    def transport(self, url, headers, payload):
        self.sent.append((url, payload))
        return self.http, {"id": "999"}

    def ready(self, slug="naming"):
        draft_id = self.store.create_draft(slug=slug, series="ops-log", backlog_id="naming", ko={
            "title": slug, "description": "요약", "tags": ["meta"], "body": good_body(slug)})
        self.store.record_quality(draft_id, True, [])
        return draft_id

    def request(self, draft_id, reply=None, bot=active, previewer=None, agy=None):
        urls = {"urls": {"ko": "https://preview.example/x/"}}
        return approval_mode.request_approval(self.config, self.store, draft_id, transport=self.transport,
                                              previewer=previewer or (lambda *a: urls),
                                              runner=agy or FakeAgy(reply), bot_state=bot)

    def basis(self, draft_id, bot=active):
        return approval_mode.authorize(self.config, self.store, draft_id, bot_state=bot)[0]

    def later(self, hours=13):
        self.config.clock.t += timedelta(hours=hours)

    # ── 거부 창 ───────────────────────────────────────────

    def test_window_opens_and_closes_by_time(self):
        draft_id = self.ready()
        result = self.request(draft_id)
        self.assertTrue(result["publish_after"])
        content = self.sent[0][1]["content"]
        self.assertIn("발행 예정", content)
        labels = [b["label"] for r in self.sent[0][1]["components"] for b in r["components"]]
        self.assertEqual(labels, ["미리보기", "보류", "승인", "반려", "접기"])
        self.assertIsNone(self.basis(draft_id))
        self.later(11)
        self.assertIsNone(self.basis(draft_id))
        self.later(2)
        self.assertEqual(self.basis(draft_id), "veto-window")
        self.store.update_draft(draft_id, note="고침", ko={"title": "바뀜"})  # 알린 판이 아니다
        self.assertIsNone(self.basis(draft_id))

    def test_every_doubt_falls_back_to_human_approval(self):
        def broken(*a):
            raise preview.PreviewError("hugo가 없다")

        cases = {"preview": {"previewer": broken}, "review": {"agy": FakeAgy(code=1)},
                 "bot": {"bot": lambda unit: "failed"}, "unknown": {"bot": lambda unit: "unknown"}, "discord": {}}
        for name, kw in cases.items():
            with self.subTest(name):
                self.http = 500 if name == "discord" else 200
                draft_id = self.ready(f"case-{name}")
                self.request(draft_id, **kw)
                self.assertEqual(self.store.approval_request(draft_id)["mode"], "required")
                self.assertNotIn("발행 예정", self.sent[-1][1]["content"] if name != "discord" else "")
                self.later(100)
                self.assertIsNone(self.basis(draft_id))
                self.store.mark_held(draft_id, "다음 경우를 위해 치운다")

    def test_modes_fail_closed(self):
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "veto")
        self.assertEqual(approval_mode.effective(self.config, "pi-llm"), "required")  # 적지 않은 시리즈
        approval_mode.state_path(self.config).write_text("{깨짐")
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "required")
        approval_mode.state_path(self.config).unlink()
        self.set_mode("off")  # 아직 없는 모드
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "required")
        approval_mode.config_path(self.config).write_text("[]")
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "required")

    def test_shipped_config_is_all_required(self):
        data = json.loads((REAL_ROOT / "ops" / "huninn" / "approval-mode.json").read_text(encoding="utf-8"))
        self.assertLessEqual(set(data.values()), set(approval_mode.MODES))

    def test_bot_must_be_up_when_publishing(self):
        draft_id = self.ready()
        self.request(draft_id)
        self.later()
        self.assertIsNone(self.basis(draft_id, bot=lambda unit: "failed"))
        self.assertEqual(self.basis(draft_id), "veto-window")

    def test_turning_the_mode_back_stops_open_windows(self):
        draft_id = self.ready()
        self.request(draft_id)
        self.later()
        self.set_mode("required")
        self.assertIsNone(self.basis(draft_id))

    def test_veto_drafts_do_not_block_but_are_limited(self):
        self.request(self.ready("one"))
        self.request(self.ready("two"))
        agy, third = FakeAgy(), self.ready("three")
        with self.assertRaises(StoreError):
            self.request(third, agy=agy)
        self.store.record_approval_request(third)  # 승인 대기는 따로 센다

    # ── 막기와 내려가기 ───────────────────────────────────

    def test_content_rejection_demotes_and_closes_other_windows(self):
        first, second = self.ready("one"), self.ready("two")
        self.request(first)
        self.request(second)
        self.later()
        decision = decisions.reject(self.config, self.store, first, "재미없다")
        self.assertIn("승인 모드로 되돌렸다", decision.demoted)
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "required")
        self.assertIsNone(self.basis(second))
        self.assertNotIn(first, approval_mode.state_path(self.config).read_text())  # 공개 레포에 초안 ID를 남기지 않는다
        self.assertTrue(approval_mode.restore(self.config, "ops-log"))
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "veto")
        self.assertIsNone(self.basis(second))  # 되돌려도 닫힌 창은 다시 열리지 않는다

    def test_process_rejection_and_required_mode_do_not_demote(self):
        draft_id = self.ready()
        self.request(draft_id)
        self.assertIsNone(decisions.reject(self.config, self.store, draft_id, "절차", reason_kind="process").demoted)
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "veto")
        other = self.ready("other")
        self.store.record_approval_request(other)
        self.assertIsNone(decisions.reject(self.config, self.store, other, "별로").demoted)

    def test_hold_then_approve(self):
        draft_id = self.ready()
        self.request(draft_id)
        self.assertTrue(decisions.hold(self.config, self.store, draft_id).demoted)
        self.later()
        self.assertIsNone(self.basis(draft_id))
        with self.assertRaises(StoreError):
            decisions.hold(self.config, self.store, draft_id)
        decisions.approve(self.config, self.store, draft_id)
        self.assertEqual(self.basis(draft_id), "operator")

    def test_failed_review_is_returned_then_held_then_demotes(self):
        draft_id = self.ready()
        result = self.request(draft_id, FAIL)
        self.assertEqual((result["requested"], result["held"]), (False, False))
        self.assertEqual(self.store.status(draft_id), "ready")
        self.assertEqual(self.sent, [])
        self.request(draft_id, FAIL)  # 같은 판을 다시 내도 불통과 수가 늘지 않는다
        self.assertEqual(ai_review.draft_failures(self.store, draft_id), 1)
        self.store.update_draft(draft_id, note="고침", ko={"title": "고친 제목"})
        self.store.record_quality(draft_id, True, [])
        self.assertTrue(self.request(draft_id, FAIL)["held"])
        self.assertEqual(self.store.status(draft_id), "held")
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "veto")
        self.request(self.ready("next"), FAIL)
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "required")
        self.assertIn("승인 모드로 되돌렸다", self.sent[-1][1]["content"])

    def test_shadow_failures_do_not_count(self):
        self.set_mode("required")
        draft_id = self.ready()
        self.request(draft_id, FAIL)
        self.assertEqual(self.store.status(draft_id), "awaiting_approval")
        self.assertEqual(ai_review.series_failures(self.store, "ops-log"), 0)


if __name__ == "__main__":
    unittest.main()
