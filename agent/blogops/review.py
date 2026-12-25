"""사람용 승인·반려 명령 (docs/blogops.md 4절). Huninn의 툴이 아니다.

    review status                 Huninn 한눈에: 마지막 사이클, 상태 점검(problems·notices), 처리할 초안
    review list [--all]           승인 대기·반려·보류 초안 (--all이면 전부)
    review show <초안ID> [--body]  요약, 품질 검사 결과, 고친 이력, 파일 경로, 미리보기 주소
    review diff <초안ID> [--en]    지난 반려 판과 지금 판의 차이 (반려가 없으면 첫 판과). Huninn이 무엇을 고쳤는지 본다
    review preview <초안ID>        승인 대기 초안의 미리보기를 (없으면) 만들고 주소를 보인다
    review approve <초안ID>        지금 내용의 해시로 승인을 기록한다
    review reject <초안ID> "사유"  반려를 기록한다. 사유는 필수. --drop이면 글감을 접는다(반려 + 보류 + 글감 blocked)
                                  --drop --keep-backlog이면 이 초안만 접고 글감은 그대로 둔다 (이미 반려된 초안도 된다)
    review receipts               발행 기록(receipt)이 없는 발행 글의 기록을 남은 기록으로 만들어 보인다. 파일은 고치지 않는다
    review pause "사유"            발행을 멈춘다. publish_post·add_english가 아무것도 올리지 않는다 (docs/phase2.md 3.5)
    review resume                 발행 정지를 푼다
    review unpublish <슬러그> "사유" [--yes]  발행한 글을 사이트에서 내린다. 사유는 커밋 메시지에 공개로 남는다

디스코드 #승인의 버튼은 같은 기록을 남긴다 (blogops/decisions.py, bot.py). 정지·내리기는 디스코드 /pause·/resume·/unpublish로도 된다.
"""
from __future__ import annotations

import argparse
import difflib
import json
import sys

from . import approval_mode, decisions, frontmatter, health, pause, preview, publish, status, unpublish
from .config import SERIES, Config
from .store import STATUS_LABELS, Store, StoreError


def _cmd_list(store: Store, args) -> None:
    drafts = store.list_drafts()
    if not args.all:
        drafts = [d for d in drafts if d["status"] not in ("published", "unpublished")]
    if not drafts:
        print("초안이 없다." if args.all else "처리할 초안이 없다. (--all로 발행된 초안까지 볼 수 있다)")
        return
    for d in drafts:
        print(f"{d['draft_id']:<36} {STATUS_LABELS[d['status']]:<8} {d['title'] or '(제목 없음)'}")


def _cmd_status(store: Store, args) -> None:
    # SSH로 Pi에 들어왔을 때 먼저 보는 화면. 고치는 것은 없다
    config = store.config
    last = status.last_cycle(config.logs_dir / status.CYCLES_LOG)
    if not last:
        print("사이클    기록 없음")
    elif last["ok"]:
        print(f"사이클    마지막 {last['at']} 성공")
    else:
        print(f"사이클    마지막 {last['at']} 실패 ({last['failing_since']}부터 {last['fail_streak']}회 연속)")
        print("          원인: logs/cycles.jsonl의 마지막 줄 result·stderr")
    paused = pause.state(config)
    print(f"발행      {'멈춤: ' + pause.describe(paused) if paused else '열림'}")
    check = health.check(config, store)
    notices = [n for n in check["notices"] if not n.startswith("지난 사이클")]  # 위 사이클 줄과 같은 말
    for label, items in (("문제", check["problems"]), ("알림", notices)):
        for item in items:
            print(f"{label}      {item}")
    if not check["problems"] and not notices:
        print("점검      이상 없음")
    print(f"Pi        CPU {check['cpu_temp_c']}°C, 디스크 여유 {check['disk_free_pct']}%, 가동 {check['uptime_hours']}시간")
    todo = [d for d in store.list_drafts() if d["status"] in ("awaiting_approval", "approved", "rejected", "held")]
    print(f"초안      처리할 것 {len(todo)}개" + "".join(
        f"\n          {STATUS_LABELS[d['status']]:<8} {d['draft_id']}" for d in todo))


def _cmd_show(store: Store, args) -> None:
    s = store.summary(args.draft_id)
    print(f"초안    {s['draft_id']}")
    print(f"상태    {STATUS_LABELS[s['status']]}")
    print(f"제목    {s['title']}")
    print(f"요약    {s['description']}")
    print(f"시리즈  {s['series']}   백로그 {s['backlog_id'] or '-'}   언어 {', '.join(s['langs'])}")
    print(f"해시    {s['hash'][:12]}")
    q = s["last_quality"]
    if q:
        result = "통과" if q["passed"] else "실패"
        print(f"품질    {result} ({q['at']})" + "".join(f"\n        - {p}" for p in q["problems"]))
    if s["last_rejection"]:
        r = s["last_rejection"]
        print(f"지난 반려 {r['at']}: {r['reason']}")
    if s["held"]:
        print(f"보류    {s['held']['reason']}")
    revisions = store.meta(args.draft_id).get("revisions", [])
    if len(revisions) > 1:
        print("고친 이력" + "".join(f"\n        {r['at']} {r['hash'][:12]} {r['note']}" for r in revisions[1:]))
    if s["status"] == "awaiting_approval":
        found = preview.current(store.config, store, args.draft_id)
        if found:
            for lang, url in found["urls"].items():
                print(f"미리보기 {lang} {url}")
    for lang, path in store.draft_paths(args.draft_id).items():
        print(f"파일    {path}")
    for path in store.asset_paths(args.draft_id):
        print(f"그림    {path.name} ({path.stat().st_size // 1000}KB)")
    if args.body:
        _, body = store.fields(args.draft_id, "ko")
        print("\n" + body)


def _cmd_diff(store: Store, args) -> None:
    lang = "en" if args.en else "ko"
    rejected = [d for d in store.decisions(args.draft_id) if d["decision"] == "rejected"]
    revisions = store.meta(args.draft_id).get("revisions", [])
    base, label = (rejected[-1]["hash"], f"지난 반려 판 ({rejected[-1]['at']})") if rejected \
        else (revisions[0]["hash"], f"첫 판 ({revisions[0]['at']})")
    now = store.content_hash(args.draft_id)
    if base == now:
        print(f"{label}에서 바뀐 것이 없다.")
        return
    old_text, new_text = store.version_text(args.draft_id, base, lang), store.version_text(args.draft_id, now, lang)
    if old_text is None:
        raise StoreError(f"{label}의 {lang}판이 남아 있지 않다 (이전 판 보관은 2026-10-27부터)")
    diff = difflib.unified_diff(old_text.splitlines(), (new_text or "").splitlines(), lineterm="",
                                fromfile=f"{label} {base[:12]}", tofile=f"지금 판 {now[:12]}")
    print("\n".join(diff))


def _cmd_preview(store: Store, args) -> None:
    result = preview.ensure(store.config, store, args.draft_id)
    print(("이미 있는 미리보기" if result["reused"] else "미리보기를 만들었다") + f": {args.draft_id}")
    for lang, url in result["urls"].items():
        print(f"{lang}  {url}")
    print("승인 대기가 끝나거나 내용이 바뀌면 이 주소는 사라진다.")


def _finish(store: Store, decision: decisions.Decision) -> None:
    for warning in decisions.finish(store.config, store, decision):
        print(f"주의: {warning}", file=sys.stderr)


def _cmd_approve(store: Store, args) -> None:
    decision = decisions.approve(store.config, store, args.draft_id)
    print(f"승인했다: {args.draft_id} (해시 {decision.hash[:12]})")
    print("다음 사이클(매일 14:00)에서 발행된다. 그 전에 내용이 바뀌면 승인은 풀린다.")
    _finish(store, decision)


def _cmd_reject(store: Store, args) -> None:
    decision = decisions.reject(store.config, store, args.draft_id, args.reason, drop=args.drop,
                                keep_backlog=args.keep_backlog,
                                reason_kind="process" if args.process else "content")
    print(f"{'접었다' if args.drop else '반려했다'}: {args.draft_id}")
    print(decisions.next_step(decision))
    _finish(store, decision)


def _cmd_hold(store: Store, args) -> None:
    decision = decisions.hold(store.config, store, args.draft_id)
    print(f"보류했다: {args.draft_id}. {decisions.next_step(decision)}")
    _finish(store, decision)


def _cmd_mode(store: Store, args) -> None:
    if args.restore:
        done = approval_mode.restore(store.config, args.restore)
        print(f"{args.restore}: " + ("내린 기록을 지웠다" if done else "내려간 적이 없다"))
    for row in approval_mode.overview(store.config):
        note = f"  (설정은 {row['configured']}, 내려감: {row['demoted'].get('reason')})" if row["demoted"] else ""
        print(f"{row['series']:<14} {row['effective']}{note}")
    print(f"올리기는 {approval_mode.config_path(store.config)}를 고쳐 커밋한다. "
          "기준(게이트 3a)은 python -m blogops.ai_review report")


def _cmd_receipts(store: Store, args) -> None:
    # 사이트 글을 고치는 것은 운영자가 한다(공개된 글이 바뀌므로). 여기서는 front matter에 넣을 줄만 보인다
    found = 0
    for d in store.list_drafts():
        meta = store.meta(d["draft_id"])
        if not meta.get("published") or meta.get("unpublished"):
            continue
        slug = meta["published"]["url"].rstrip("/").rsplit("/", 1)[-1]
        path = store.config.site_dir / "content" / "posts" / slug / "index.ko.md"
        try:
            fields, _ = frontmatter.parse(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"{slug}: 글을 읽지 못했다 ({e})", file=sys.stderr)
            continue
        if "receipt" in fields:
            continue
        found += 1
        record = publish.backfill_receipt(store.config, store, d["draft_id"])
        print(f"{path}\nreceipt: {json.dumps(record, ensure_ascii=False)}\n")
    if not found:
        print("발행 기록이 빠진 글이 없다.")
    else:
        print(f"{found}편. 위 줄을 각 한국어판 front matter에 넣는다(영어판은 한국어판 기록을 쓴다). "
              "Pi 상태는 남아 있지 않아 빠진다.")


def _cmd_pause(store: Store, args) -> None:
    record = pause.pause(store.config, args.reason, via="cli")
    print(f"발행을 멈췄다 ({record['at']}). 풀 때까지 Huninn은 발행·영어판을 올리지 않는다. 풀기: review resume")


def _cmd_resume(store: Store, args) -> None:
    result = pause.resume(store.config, via="cli")
    print("발행 정지를 풀었다." if result["removed"] else "정지 파일이 없었다.")
    if result["still_paused"]:
        print(f"아직 멈춰 있다: {pause.describe(result['still_paused'])} (huninn.env의 {pause.ENV_KEY}를 지운다)")


def _cmd_unpublish(store: Store, args) -> None:
    if not args.yes:
        answer = input(f"{args.slug}를 사이트에서 내린다. 사유는 커밋 메시지에 공개로 남는다. 계속할까? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("그만뒀다.")
            return
    result = unpublish.unpublish_post(store.config, store, args.slug, args.reason, via="cli")
    print(f"내렸다: {result['title']} (커밋 {result['commit']})")
    if result["draft_id"]:
        print(f"초안 {result['draft_id']}은 '내림' 상태로 남고 다시 발행되지 않는다.")
    for warning in result["warnings"]:
        print(f"주의: {warning}", file=sys.stderr)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="review", description="Huninn 초안 승인·반려")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Huninn 한눈에 (마지막 사이클, 상태 점검, 처리할 초안)")
    p = sub.add_parser("list", help="처리할 초안 목록")
    p.add_argument("--all", action="store_true", help="발행된 초안까지")
    p = sub.add_parser("show", help="초안 요약")
    p.add_argument("draft_id")
    p.add_argument("--body", action="store_true", help="한국어 본문까지 출력")
    p = sub.add_parser("diff", help="지난 반려 판과 지금 판의 차이")
    p.add_argument("draft_id")
    p.add_argument("--en", action="store_true", help="영어판을 비교")
    p = sub.add_parser("preview", help="승인 대기 초안의 미리보기 주소")
    p.add_argument("draft_id")
    p = sub.add_parser("approve", help="승인")
    p.add_argument("draft_id")
    p = sub.add_parser("reject", help="반려 (사유 필수)")
    p.add_argument("draft_id")
    p.add_argument("reason")
    p.add_argument("--drop", action="store_true", help="이 글감을 접는다: 반려 + 보류 + 글감 blocked")
    p.add_argument("--keep-backlog", action="store_true",
                   help="--drop과 같이: 이 초안만 접고 글감은 그대로 둔다. 같은 글감을 다른 초안이 이어 쓸 때")
    p.add_argument("--process", action="store_true",
                   help="글이 아니라 절차 때문에 반려한다 (자동 심사 일치율에서 뺀다)")
    p = sub.add_parser("hold", help="사후 거부 창을 멈추고 사람 승인으로 돌리기")
    p.add_argument("draft_id")
    p = sub.add_parser("mode", help="시리즈별 발행 모드 보기, 자동으로 내려간 모드 되돌리기")
    p.add_argument("--restore", metavar="시리즈", choices=SERIES)
    sub.add_parser("receipts", help="발행 기록이 빠진 발행 글의 기록 (보이기만 한다)")
    p = sub.add_parser("pause", help="발행 멈추기 (사유 필수)")
    p.add_argument("reason")
    sub.add_parser("resume", help="발행 정지 풀기")
    p = sub.add_parser("unpublish", help="발행한 글 내리기 (사유 필수, 커밋 메시지에 공개)")
    p.add_argument("slug")
    p.add_argument("reason")
    p.add_argument("--yes", action="store_true", help="묻지 않고 내린다")
    args = parser.parse_args(argv)

    store = Store(Config.from_env())
    handler = {"status": _cmd_status, "list": _cmd_list, "show": _cmd_show, "diff": _cmd_diff, "preview": _cmd_preview,
               "approve": _cmd_approve, "reject": _cmd_reject, "receipts": _cmd_receipts, "hold": _cmd_hold, "mode": _cmd_mode,
               "pause": _cmd_pause, "resume": _cmd_resume, "unpublish": _cmd_unpublish}[args.command]
    try:
        handler(store, args)
    except (StoreError, preview.PreviewError, unpublish.UnpublishError, ValueError) as e:
        print(f"review: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
