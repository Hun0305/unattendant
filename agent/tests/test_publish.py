import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from blogops import backlog, frontmatter, publish
from blogops.config import find_tool
from blogops.publish import PublishError
from helpers import git, good_body, make_publish_env

KO = {"title": '이름 짓기: "unattendant"가 되기까지', "description": "탈락한 후보와 고른 이유",
      "tags": ["meta"], "body": good_body()}


def ok(url, title):
    return True


@unittest.skipUnless(find_tool("hugo"), "hugo가 있어야 한다")
class PublishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config, self.store, self.origin = make_publish_env(self.tmp.name)
        self.site = self.config.site_dir

    def tearDown(self):
        self.tmp.cleanup()

    def approved(self, slug="naming", backlog_id="naming", ko=KO):
        draft_id = self.store.create_draft(slug=slug, series="ops-log", ko=ko, backlog_id=backlog_id)
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        self.store.record_decision(draft_id, "approved")
        return draft_id

    def head(self, repo):
        return git(repo, "log", "-1", "--format=%an|%ae|%s").stdout.strip()

    def test_publish(self):
        draft_id = self.approved()
        result = publish.publish_post(self.config, self.store, draft_id, verify=ok)
        self.assertTrue(result["pushed"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["url"], "https://example.org/posts/naming/")
        # 사이트 원본에 date가 들어간 글, 실제 public/ 빌드
        fields, _ = frontmatter.parse((self.site / "content/posts/naming/index.ko.md").read_text(encoding="utf-8"))
        self.assertEqual(fields["date"], result["at"])
        self.assertEqual(fields["title"], KO["title"])
        self.assertTrue((self.site / "public/posts/naming/index.html").exists())
        # 커밋은 작성자 Huninn, origin에도 올라갔다
        self.assertEqual(self.head(self.site), f'Huninn|huninn@unattendant.dev|content(ai): {KO["title"]}')
        self.assertEqual(self.head(self.origin), self.head(self.site))
        body = git(self.site, "log", "-1", "--format=%b").stdout
        self.assertIn(f"초안 {draft_id}", body)
        self.assertIn("백로그 글감 naming", body)
        # 상태와 백로그
        self.assertEqual(self.store.status(draft_id), "published")
        self.assertEqual(backlog.items(self.config, "published")[0]["id"], "naming")

    def veto_ready(self):
        (self.config.root / "ops" / "huninn").mkdir(parents=True, exist_ok=True)
        (self.config.root / "ops" / "huninn" / "approval-mode.json").write_text('{"ops-log": "veto"}')
        draft_id = self.store.create_draft(slug="naming", series="ops-log", ko=KO, backlog_id="naming")
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id, mode="veto")
        self.store.open_veto_window(draft_id, self.store.content_hash(draft_id), "2026-01-01T00:00:00+09:00")
        return draft_id

    def test_publish_after_veto_window(self):
        draft_id = self.veto_ready()
        with mock.patch("blogops.health.unit_state", return_value="active"):
            result = publish.publish_post(self.config, self.store, draft_id, verify=ok)
        self.assertEqual(result["approval"], "veto-window")
        fields, _ = frontmatter.parse((self.site / "content/posts/naming/index.ko.md").read_text(encoding="utf-8"))
        self.assertEqual(fields["receipt"]["approval"], "veto-window")
        self.assertNotIn("approved", fields["receipt"])  # 사람이 승인한 것처럼 보이지 않게
        body = git(self.site, "log", "-1", "--format=%b").stdout
        self.assertIn("사후 거부 창", body)
        self.assertNotIn("운영자 승인", body)

    def test_veto_during_build_rolls_back(self):
        draft_id, real = self.veto_ready(), publish._build
        before = self.head(self.site)

        def build(*args):
            real(*args)
            self.store.record_decision(draft_id, "rejected", reason="잠깐")

        with mock.patch("blogops.health.unit_state", return_value="active"), \
                mock.patch("blogops.publish._build", side_effect=build), self.assertRaises(PublishError):
            publish.publish_post(self.config, self.store, draft_id, verify=ok)
        self.assertEqual(self.store.status(draft_id), "rejected")
        self.assertEqual(self.head(self.site), before)
        self.assertFalse((self.site / "content/posts/naming").exists())
        self.assertFalse((self.site / "public/posts/naming/index.html").exists())

    def test_receipt(self):
        draft_id = self.store.create_draft(slug="naming", series="ops-log", ko=KO, backlog_id="naming",
                                           model="claude-sonnet-5-5")
        self.store.record_quality(draft_id, False, ["짧다"])
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        self.store.record_decision(draft_id, "rejected", reason="제목이 전문용어뿐이다")
        self.store.update_draft(draft_id, note="제목을 고쳤다", ko={"title": "이름은 이렇게 정했다"})
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        self.store.record_decision(draft_id, "approved")
        with mock.patch.dict("os.environ", {"BLOGOPS_CYCLE_ID": "cycle-20261027T140000"}), \
                mock.patch.object(publish.status, "cpu_temp_c", return_value=48.3), \
                mock.patch.object(publish.status, "memory_gb", return_value=None):
            publish.publish_post(self.config, self.store, draft_id, verify=ok)
        fields, _ = frontmatter.parse((self.site / "content/posts/naming/index.ko.md").read_text(encoding="utf-8"))
        r = fields["receipt"]
        self.assertEqual((r["cycle"], r["quality_checks"], r["rejections"], r["cpu_temp_c"]),
                         ("cycle-20261027T140000", 3, 1, 48.3))
        self.assertEqual(r["model"], "claude-sonnet-5-5")
        self.assertEqual(r["approved"], self.store.decisions(draft_id)[-1]["at"])
        self.assertNotIn("mem_used_gb", r)  # 읽지 못한 값은 뺀다
        self.assertNotIn("제목이 전문용어뿐이다", (self.site / "content/posts/naming/index.ko.md").read_text())

    def test_backfill_receipt_from_records(self):
        # 발행 기록 기능 전에 발행된 글: 남은 기록(meta, 승인 기록, cycles.jsonl)으로 다시 만든다
        draft_id = self.store.create_draft(slug="naming", series="ops-log", ko=KO)
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        self.store.record_decision(draft_id, "approved")
        publish.publish_post(self.config, self.store, draft_id, verify=ok)
        meta_path = self.config.drafts_dir / draft_id / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["created_at"] = "2026-10-01T14:01:00+09:00"  # 초안은 전날 사이클에서 썼다
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(PublishError):
            publish.backfill_receipt(self.config, self.store,
                                     self.store.create_draft(slug="other", series="ops-log", ko=KO))
        cycles = [
            {"ts": "2026-10-01T14:05:00+09:00", "started": "2026-10-01T14:00:00+09:00", "cycle": "cycle-draft",
             "model": "claude-sonnet-5-5"},
            {"ts": meta["published"]["at"], "started": meta["published"]["at"], "cycle": "cycle-dry", "dry_run": True},
            {"ts": meta["published"]["at"], "started": meta["published"]["at"], "cycle": "cycle-pub", "model": "x"},
        ]
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.config.logs_dir / "cycles.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in cycles) + "깨진 줄\n", encoding="utf-8")
        r = publish.backfill_receipt(self.config, self.store, draft_id)
        self.assertEqual((r["cycle"], r["model"], r["quality_checks"], r["rejections"]),
                         ("cycle-pub", "claude-sonnet-5-5", 1, 0))  # 모델은 초안을 쓴 사이클 것
        self.assertEqual(r["approved"], self.store.decisions(draft_id)[-1]["at"])
        self.assertIn("backfilled", r)
        self.assertNotIn("cpu_temp_c", r)  # 발행하던 순간의 Pi 상태는 남아 있지 않다

    def test_review_receipts_lists_posts_without_receipt(self):
        from blogops import review
        draft_id = self.store.create_draft(slug="naming", series="ops-log", ko=KO)
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        self.store.record_decision(draft_id, "approved")
        publish.publish_post(self.config, self.store, draft_id, verify=ok)
        post = self.site / "content/posts/naming/index.ko.md"
        before = post.read_text(encoding="utf-8")
        env = {"BLOGOPS_ROOT": str(self.config.root), "BLOGOPS_SITE_DIR": str(self.site)}
        with mock.patch.dict("os.environ", env), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            review.main(["receipts"])
        self.assertIn("발행 기록이 빠진 글이 없다", out.getvalue())  # 새로 발행한 글에는 이미 있다
        fields, body = frontmatter.parse(before)
        fields.pop("receipt")
        post.write_text(frontmatter.render(fields, body), encoding="utf-8")
        with mock.patch.dict("os.environ", env), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            review.main(["receipts"])
        self.assertIn('receipt: {"', out.getvalue())
        self.assertIn("1편", out.getvalue())
        self.assertNotIn("receipt", post.read_text(encoding="utf-8"))  # 파일은 고치지 않는다

    def card_script(self, fail=False):
        # 사이트의 scripts/og-card.py 대신: 언어판마다 cover.<lang>.png를 쓰거나 실패한다
        script = self.site / "scripts" / "og-card.py"
        script.parent.mkdir(exist_ok=True)
        script.write_text("import sys, pathlib\n" + ("sys.exit('글꼴이 없다')\n" if fail else
                          "post = pathlib.Path(__file__).parent.parent / 'content/posts' / sys.argv[2]\n"
                          "for md in post.glob('index.*.md'):\n"
                          "    (post / ('cover.' + md.name.split('.')[1] + '.png')).write_bytes(b'png')\n"))
        return mock.patch.object(publish, "SYSTEM_PYTHON", sys.executable)

    def approved_draft(self, slug="naming"):
        draft_id = self.store.create_draft(slug=slug, series="ops-log", ko=KO)
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        self.store.record_decision(draft_id, "approved")
        return draft_id

    def test_publish_makes_cover_cards(self):
        with self.card_script():
            result = publish.publish_post(self.config, self.store, self.approved_draft(), verify=ok)
        self.assertEqual(result["warnings"], [])
        self.assertTrue((self.site / "content/posts/naming/cover.ko.png").exists())
        tracked = git(self.site, "ls-files", "content/posts/naming").stdout.split()
        self.assertIn("content/posts/naming/cover.ko.png", tracked)  # 글과 같은 커밋에 들어간다

    def test_cover_card_failure_is_only_a_warning(self):
        with self.card_script(fail=True):
            result = publish.publish_post(self.config, self.store, self.approved_draft(), verify=ok)
        self.assertTrue(result["pushed"])
        self.assertTrue(any("카드" in w for w in result["warnings"]), result["warnings"])
        self.assertFalse(list((self.site / "content/posts/naming").glob("cover.*")))

    def test_publish_copies_figures(self):
        shortcode = self.site / "layouts" / "_shortcodes"
        shortcode.mkdir()
        (shortcode / "fig.html").write_text('<figure>{{ .Get "caption" }}</figure>')
        ko = {**KO, "body": good_body() + '\n\n{{< fig src="a.svg" caption="그림" >}}\n'}
        draft_id = self.store.create_draft(slug="fig-post", series="ops-log", ko=ko)
        (self.config.drafts_dir / draft_id / "a.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        self.store.record_decision(draft_id, "approved")
        publish.publish_post(self.config, self.store, draft_id, verify=ok)
        self.assertTrue((self.site / "content/posts/fig-post/a.svg").exists())
        self.assertIn("a.svg", git(self.site, "show", "--stat", "--format=%b", "HEAD").stdout)
        self.assertIn("그림 1개: a.svg", git(self.site, "log", "-1", "--format=%b").stdout)
        self.assertTrue((self.site / "public/posts/fig-post/a.svg").exists())

    def test_figure_changed_after_approval_blocks_publish(self):
        draft_id = self.store.create_draft(slug="fig-post2", series="ops-log", ko=KO)
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        self.store.record_decision(draft_id, "approved")
        (self.config.drafts_dir / draft_id / "late.png").write_bytes(b"x")  # 승인 뒤에 몰래 들어온 그림
        with self.assertRaises(PublishError):
            publish.publish_post(self.config, self.store, draft_id, verify=ok)

    def test_only_approved_version(self):
        draft_id = self.store.create_draft(slug="naming", series="ops-log", ko=KO)
        with self.assertRaises(PublishError):  # 작성 중
            publish.publish_post(self.config, self.store, draft_id, verify=ok)
        self.store.record_quality(draft_id, True, [])
        self.store.record_approval_request(draft_id)
        with self.assertRaises(PublishError):  # 승인 대기
            publish.publish_post(self.config, self.store, draft_id, verify=ok)
        self.store.record_decision(draft_id, "approved")
        path = self.store.draft_paths(draft_id)["ko"]
        path.write_text(path.read_text(encoding="utf-8") + "\n승인 뒤 덧붙인 문장\n", encoding="utf-8")
        with self.assertRaises(PublishError):  # 승인 뒤 바뀜
            publish.publish_post(self.config, self.store, draft_id, verify=ok)
        self.assertFalse((self.site / "content/posts/naming").exists())

    def test_one_per_day(self):
        a = self.approved(slug="first", backlog_id=None, ko={**KO, "title": "첫째 글"})
        b = self.approved(slug="second", backlog_id=None, ko={**KO, "title": "둘째 글"})
        publish.publish_post(self.config, self.store, a, verify=ok)
        with self.assertRaisesRegex(PublishError, "오늘은 이미"):
            publish.publish_post(self.config, self.store, b, verify=ok)

    def test_build_failure_rolls_back(self):
        before = self.head(self.site)
        draft_id = self.approved(ko={**KO, "body": good_body("{{< 없는단축코드 >}}")})
        with self.assertRaises(PublishError):
            publish.publish_post(self.config, self.store, draft_id, verify=ok)
        self.assertFalse((self.site / "content/posts/naming").exists())
        self.assertEqual(self.head(self.site), before)
        self.assertEqual(git(self.site, "status", "--porcelain").stdout, "")
        self.assertTrue((self.site / "public/posts/starting-unattendant/index.html").exists())  # 기존 글은 그대로
        self.assertEqual(self.store.status(draft_id), "approved")  # 고쳐서 다시 할 수 있다

    def test_push_conflict_rebases(self):
        other = Path(self.tmp.name) / "other"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(other)], check=True)
        (other / "README.md").write_text("사람이 먼저 push한 변경\n", encoding="utf-8")
        git(other, "add", "README.md")
        git(other, "commit", "-q", "-m", "사람 커밋")
        git(other, "push", "-q", "origin", "main")
        result = publish.publish_post(self.config, self.store, self.approved_draft(), verify=ok)
        self.assertTrue(result["pushed"])
        subjects = git(self.origin, "log", "--format=%s", "-3").stdout.splitlines()
        self.assertEqual(subjects[:2], [f'content(ai): {KO["title"]}', "사람 커밋"])

    def test_push_failure_and_unverified(self):
        git(self.site, "remote", "set-url", "origin", str(Path(self.tmp.name) / "없는-저장소.git"))
        result = publish.publish_post(self.config, self.store, self.approved(), verify=lambda url, title: False)
        self.assertFalse(result["pushed"])
        self.assertFalse(result["verified"])
        self.assertEqual(len(result["warnings"]), 2)
        self.assertEqual(self.store.status(result["draft_id"]), "published")  # 글은 이미 사이트에 올라갔다


class BacklogTest(unittest.TestCase):
    def setUp(self):
        from helpers import make_env
        self.tmp = tempfile.TemporaryDirectory()
        self.config, _ = make_env(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_and_add(self):
        backlog.set_status(self.config, "naming", "drafting")
        self.assertEqual(backlog.items(self.config, "drafting")[0]["id"], "naming")
        for args in (("naming", "unknown"), ("nope", "idea"), ("naming", "blocked")):
            with self.assertRaises(backlog.BacklogError, msg=args):
                backlog.set_status(self.config, *args)
        backlog.set_status(self.config, "naming", "dropped", note="이미 첫 글에서 다뤘다")
        self.assertIn("이미 첫 글에서 다뤘다", backlog.items(self.config, "dropped")[0]["notes"])
        item = backlog.add_item(self.config, item_id="rss-fix", title="RSS에 소개 페이지가 섞였던 일", series="ops-log",
                                sources=["ops/README.md"])
        self.assertEqual(item["added_by"], "huninn")
        for kwargs in ({"item_id": "rss-fix"}, {"item_id": "Bad_ID"}, {"item_id": "x", "series": "nope"}):
            with self.assertRaises(backlog.BacklogError, msg=kwargs):
                backlog.add_item(self.config, **{"title": "t", "series": "ops-log", "sources": ["ops/README.md"], **kwargs})

    def test_huninn_items_need_readable_sources(self):
        add = lambda item_id, **kw: backlog.add_item(self.config, item_id=item_id, title="t", series="ops-log", **kw)
        for sources in (None, [], ["logs/x.jsonl"], ["docs/없는파일.md"], ["ops/README.md", ".env"]):
            with self.assertRaises(backlog.BacklogError, msg=sources):
                add("no-source", sources=sources)
        # 경로 뒤 괄호 설명과 커밋 출처는 받는다. 운영자가 더하는 글감은 검사하지 않는다
        self.assertEqual(add("with-note", sources=["docs/pre-commit.md (실험 기록 1~5)"])["status"], "idea")
        self.assertEqual(add("from-commit", sources=["git:2c98020a1b2c"])["status"], "idea")
        self.assertEqual(add("by-operator", added_by="operator")["sources"], [])

    def test_idea_cap_applies_to_huninn_only(self):
        for n in range(backlog.MAX_IDEAS):  # 시작할 때 idea가 1개(naming) 있다
            backlog.add_item(self.config, item_id=f"x-{n}", title="t", series="ops-log", sources=["ops/README.md"],
                             added_by="operator")
        with self.assertRaises(backlog.BacklogError):
            backlog.add_item(self.config, item_id="one-more", title="t", series="ops-log", sources=["ops/README.md"])
        backlog.set_status(self.config, "x-0", "dropped", note="시험")
        backlog.set_status(self.config, "x-1", "dropped", note="시험")
        self.assertEqual(backlog.add_item(self.config, item_id="one-more", title="t", series="ops-log",
                                          sources=["ops/README.md"])["id"], "one-more")


if __name__ == "__main__":
    unittest.main()
