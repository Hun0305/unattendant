import contextlib
import fcntl
import io
import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from blogops import backlog, frontmatter, health, pause, publish, review, translate, unpublish
from blogops.config import find_tool
from blogops.publish import PublishError
from blogops.unpublish import UnpublishError
from helpers import git, good_body, make_env, make_publish_env

KO = {"title": "내릴 글", "description": "내리기 시험", "tags": ["meta"], "body": good_body()}


def ok(url, title):
    return True


def isolate_env(case, root):
    """매장의 진짜 huninn.env를 읽지 않게 시험용 파일만 본다."""
    env_file = Path(root) / "test.env"
    env_file.write_text("")
    patcher = mock.patch.dict("os.environ", {"BLOGOPS_ENV_FILE": str(env_file)})
    patcher.start()
    case.addCleanup(patcher.stop)
    os.environ.pop(pause.ENV_KEY, None)
    return env_file


class PauseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config, self.store = make_env(self.tmp.name)
        self.env_file = isolate_env(self, self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pause_and_resume(self):
        self.assertIsNone(pause.state(self.config))
        pause.check(self.config)
        pause.pause(self.config, "글 하나를 다시 보고 싶다", via="discord")
        s = pause.state(self.config)
        self.assertEqual((s["source"], s["via"], s["reason"]), ("file", "discord", "글 하나를 다시 보고 싶다"))
        with self.assertRaisesRegex(pause.PausedError, "다시 시도하지 말고"):
            pause.check(self.config)
        result = pause.resume(self.config)
        self.assertTrue(result["removed"])
        self.assertIsNone(result["still_paused"])
        self.assertFalse(pause.resume(self.config)["removed"])
        events = [json.loads(line)["event"] for p in self.config.logs_dir.glob("2026-*.jsonl")
                  for line in p.read_text().splitlines()]
        self.assertIn("publish_paused", events)
        self.assertIn("publish_resumed", events)

    def test_reason_required(self):
        with self.assertRaises(ValueError):
            pause.pause(self.config, "  ")

    def test_broken_file_still_pauses(self):
        pause.path(self.config).write_text("{깨짐")
        self.assertEqual(pause.state(self.config)["reason"], "정지 파일을 읽지 못했다")

    def test_env_pause_is_not_lifted_by_resume(self):
        with mock.patch.dict("os.environ", {pause.ENV_KEY: "1"}):
            self.assertEqual(pause.state(self.config)["source"], "env")
            pause.pause(self.config, "둘 다")
            self.assertEqual(pause.resume(self.config)["still_paused"]["source"], "env")

    def test_env_file_value(self):
        self.env_file.write_text(f"{pause.ENV_KEY}=yes\n")
        self.assertEqual(pause.state(self.config)["source"], "env")

    def test_publish_and_english_refuse_while_paused(self):
        pause.pause(self.config, "점검")
        with self.assertRaisesRegex(PublishError, "운영자가 발행을 멈춰 두었다"):
            publish.publish_post(self.config, self.store, "없는-초안")
        with self.assertRaisesRegex(PublishError, "운영자가 발행을 멈춰 두었다"):
            translate.add_english(self.config, "starting-unattendant", title="t", description="d", tags=[], body="b")

    def test_health_notice(self):
        pause.pause(self.config, "점검")
        with mock.patch.object(health.urllib.request, "urlopen", side_effect=OSError("시험")):
            result = health.check(self.config, self.store, bot_state=lambda unit: "active", status_age=lambda c: 3.0)
        notices = result.get("notices", [])
        self.assertTrue(any("발행을 멈춰" in n for n in notices), notices)

    def test_review_pause_resume(self):
        env = {"BLOGOPS_ROOT": str(self.config.root), "BLOGOPS_ENV_FILE": str(self.config.root / "none.env")}
        with mock.patch.dict("os.environ", env), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(review.main(["pause", "점검"]), 0)
            self.assertTrue(pause.path(self.config).exists())
            self.assertEqual(review.main(["resume"]), 0)
            self.assertFalse(pause.path(self.config).exists())
        self.assertIn("발행 정지를 풀었다", out.getvalue())


class RequestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config, self.store = make_env(self.tmp.name)
        isolate_env(self, self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def watch(self, active=True):
        from blogops import ondemand
        return mock.patch.object(ondemand, "watcher_active", return_value=active)

    def test_unwatched(self):
        with self.watch(False):
            self.assertEqual(unpublish.request(self.config, "starting-unattendant", "사유")["status"], "unwatched")
        self.assertFalse(unpublish.request_path(self.config).exists())

    def test_requested_then_busy(self):
        with self.watch():
            self.assertEqual(unpublish.request(self.config, "starting-unattendant", "사유")["status"], "requested")
            self.assertEqual(unpublish.request(self.config, "starting-unattendant", "사유")["status"], "busy")
        req = json.loads(unpublish.request_path(self.config).read_text())
        self.assertEqual((req["slug"], req["reason"], req["via"]), ("starting-unattendant", "사유", "discord"))

    def test_bad_requests(self):
        with self.watch():
            for slug, reason, msg in [("../x", "사유", "슬러그"), ("starting-unattendant", " ", "사유"),
                                      ("missing-post", "사유", "발행된 글이 없다")]:
                with self.assertRaisesRegex(UnpublishError, msg):
                    unpublish.request(self.config, slug, reason)

    def test_run_request_failure_alerts(self):
        unpublish.request_path(self.config).write_text(json.dumps({"slug": "missing-post", "reason": "사유"}))
        sent = []
        with mock.patch.object(unpublish.notify, "notify_human", side_effect=lambda *a, **k: sent.append(a)):
            with self.assertRaises(UnpublishError):
                unpublish.run_request(self.config, self.store)
        self.assertFalse(unpublish.request_path(self.config).exists())  # 같은 요청으로 계속 돌지 않는다
        self.assertEqual(sent[0][1], "critical")

    def test_run_request_without_file(self):
        self.assertIsNone(unpublish.run_request(self.config, self.store))


@unittest.skipUnless(find_tool("hugo"), "hugo가 있어야 한다")
class UnpublishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config, self.store, self.origin = make_publish_env(self.tmp.name)
        self.site = self.config.site_dir
        isolate_env(self, self.tmp.name)
        self.sent = []
        patcher = mock.patch.object(unpublish.notify, "send", side_effect=lambda *a, **k: self.sent.append(a))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def publish(self):
        draft_id = self.store.create_draft(slug="naming", series="ops-log", ko=KO, backlog_id="naming")
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        self.store.record_decision(draft_id, "approved")
        publish.publish_post(self.config, self.store, draft_id, verify=ok)
        return draft_id

    def test_unpublish_demotes_veto_series(self):
        from blogops import approval_mode
        self.publish()
        path = approval_mode.config_path(self.config)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"ops-log": "veto"}')
        unpublish.unpublish_post(self.config, self.store, "naming", "틀린 수치",
                                 gone=lambda url: True, indexer=lambda c, urls: None)
        self.assertEqual(approval_mode.effective(self.config, "ops-log"), "required")
        self.assertTrue(any("승인 모드로 되돌렸다" in str(a) for a in self.sent))

    def test_unpublish(self):
        draft_id = self.publish()
        result = unpublish.unpublish_post(self.config, self.store, "naming", "사실과 다른 수치가 있다",
                                          gone=lambda url: True, indexer=lambda c, urls: None)
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["draft_id"], draft_id)
        self.assertFalse((self.site / "content/posts/naming").exists())
        self.assertFalse((self.site / "public/posts/naming/index.html").exists())
        self.assertTrue((self.site / "public/posts/starting-unattendant/index.html").exists())
        # 운영자 이름의 content(human) 커밋, 사유는 본문에, origin에도
        self.assertEqual(git(self.site, "log", "-1", "--format=%s").stdout.strip(), "content(human): 내릴 글 내림")
        self.assertNotEqual(git(self.site, "log", "-1", "--format=%an").stdout.strip(), "Huninn")
        self.assertIn("사실과 다른 수치가 있다", git(self.site, "log", "-1", "--format=%b").stdout)
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s").stdout.strip(), "content(human): 내릴 글 내림")
        self.assertEqual(git(self.site, "status", "--porcelain").stdout, "")
        # 기록: 상태 "내림", 다시 발행되지 않음, 글감 blocked
        self.assertEqual(self.store.status(draft_id), "unpublished")
        self.assertEqual(self.store.meta(draft_id)["unpublished"]["reason"], "사실과 다른 수치가 있다")
        self.assertEqual(backlog.items(self.config, "blocked")[0]["id"], "naming")
        with self.assertRaises(PublishError):
            publish.publish_post(self.config, self.store, draft_id, verify=ok)
        self.assertIn("🗑", self.sent[0][2])

    def test_no_such_post(self):
        with self.assertRaisesRegex(UnpublishError, "발행된 글이 없다"):
            unpublish.unpublish_post(self.config, self.store, "naming", "사유")

    def test_build_failure_restores(self):
        self.publish()
        before = git(self.site, "rev-parse", "HEAD").stdout
        fake = mock.Mock(returncode=1, stderr="빌드 실패", stdout="")
        real = publish._real_build
        calls = []

        def build(site):
            calls.append(1)
            return fake if len(calls) == 1 else real(site)
        with mock.patch.object(publish, "_real_build", side_effect=build):
            with self.assertRaisesRegex(UnpublishError, "되돌렸다"):
                unpublish.unpublish_post(self.config, self.store, "naming", "사유", gone=lambda u: True)
        self.assertTrue((self.site / "content/posts/naming/index.ko.md").exists())
        self.assertEqual(git(self.site, "rev-parse", "HEAD").stdout, before)
        self.assertEqual(git(self.site, "status", "--porcelain").stdout, "")

    def test_cycle_lock(self):
        self.publish()
        with open(self.config.logs_dir / ".cycle.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaisesRegex(UnpublishError, "사이클이 돌고 있어"):
                unpublish.unpublish_post(self.config, self.store, "naming", "사유", gone=lambda u: True)
        self.assertTrue((self.site / "content/posts/naming").exists())

    def test_warnings(self):
        self.publish()
        git(self.site, "remote", "set-url", "origin", str(Path(self.tmp.name) / "없는-저장소.git"))
        result = unpublish.unpublish_post(self.config, self.store, "naming", "사유", gone=lambda u: False,
                                          indexer=lambda c, urls: None)
        self.assertFalse(result["pushed"])
        self.assertEqual(len(result["warnings"]), 2)

    def test_receipt_records_operator_approval(self):
        self.publish()
        fields, _ = frontmatter.parse((self.site / "content/posts/naming/index.ko.md").read_text(encoding="utf-8"))
        self.assertEqual(fields["receipt"]["approval"], "operator")


if __name__ == "__main__":
    unittest.main()
