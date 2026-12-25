"""운영자의 결정: 승인, 반려, 접기 (docs/blogops.md 4·11절). review 명령과 디스코드 봇이 같이 쓴다.

기록(store)과 로그는 여기서 한 번만 남기고, 어디서 결정했는지는 via(cli·discord)로 구분한다.
결정 뒤 정리(#승인 메시지의 버튼 걷어내기, 미리보기 삭제)는 finish()가 따로 한다.
디스코드는 버튼에 3초 안에 응답해야 해서, 봇은 응답한 다음에 finish()를 부른다.

접기(drop) = 반려 + 보류 + 글감 blocked. 사유가 "고쳐라"가 아니라 "이 주제는 그만"일 때 쓴다.
반려만 하면 Huninn이 같은 글을 다시 고치려 한다.
keep_backlog=True면 글감은 그대로 두고 이 초안만 접는다. 같은 글감을 다른 초안(예: 시리즈를 바꿔 다시 쓴 판)이
이어 쓰고 있을 때 쓴다. 이미 반려됐거나 작성 중인 초안도 접을 수 있다. 이때는 반려 기록을 더 남기지 않는다.

반려와 접기는 사이클을 바로 한 번 더 돌린다(ondemand.py, 하루 5회까지). 승인은 그렇지 않다. 승인한 글은 다음 14:00에 발행된다.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from . import ai_review, approval_mode, backlog, buttons, env, log, notify, ondemand, preview
from .config import Config
from .httpjson import Transport
from .store import STATUS_LABELS, Store, StoreError

KINDS = ("approved", "rejected", "dropped", "hold")
HEADS = {"approved": "✅ **승인함**", "rejected": "❌ **반려함**", "dropped": "🗂 **접음**",
         "hold": "✋ **보류함**"}
HOLD_NEXT = "거부 창을 닫았다. 승인해야 발행된다."
APPROVED_NEXT = "다음 사이클(매일 14:00)에서 발행된다. 그 전에 내용이 바뀌면 승인은 풀린다."
WHAT_NEXT = {  # 반려·접기 뒤 사이클이 하는 일 (ops/huninn/prompt.md의 3번, 4번)
    "rejected": "Huninn이 사유를 읽고 고친 뒤, 품질 검사를 거쳐 다시 승인을 요청한다",
    "dropped": "Huninn이 다른 글감으로 새 초안을 쓴다",
}
DROPPED_NOTE = "이 글은 더 고치지 않고 글감은 blocked로 바꿨다. "
KEPT_NOTE = "이 글은 더 고치지 않고 글감은 그대로 뒀다. "
KEPT_NEXT = "Huninn이 같은 글감의 다른 초안을 이어 쓰거나 다음 글감으로 새 초안을 쓴다"
# 승인 대기·승인 상태가 아니어도 접을 수 있는 상태 (반려 기록 없이 보류만 한다, keep_backlog일 때)
HOLD_ONLY_STATUSES = ("rejected", "writing", "ready")


@dataclass(frozen=True)
class Decision:
    draft_id: str
    kind: str  # approved | rejected | dropped
    hash: str
    at: str
    via: str
    reason: Optional[str] = None
    warnings: tuple[str, ...] = ()  # 결정은 났지만 곁다리 처리(글감 상태 등)가 안 된 것
    cycle: Optional[dict] = None  # 반려·접기 뒤 사이클을 바로 돌려 달라는 요청의 결과 (ondemand.request)
    demoted: Optional[str] = None  # 사후 거부 창에서 막아 시리즈가 승인 모드로 내려갔으면 #긴급에 보낼 문장
    backlog_kept: bool = False  # 접었지만 글감은 그대로 뒀다 (keep_backlog)


def preflight(store: Store, draft_id: str, hash12: str) -> dict:
    """버튼을 눌렀을 때 먼저 본다. 사람이 본 그 버전이 아직 승인 대기가 아니면 StoreError (메시지는 그대로 보여 준다)."""
    summary = store.summary(draft_id)
    if not summary["hash"].startswith(hash12):
        raise StoreError("본 뒤에 초안이 바뀌었다. 최신 승인 요청 메시지에서 다시 확인해라")
    if summary["status"] != "awaiting_approval":
        raise StoreError(f"이미 처리됐거나 승인 대기가 아니다 (지금: {STATUS_LABELS[summary['status']]})")
    return summary


def approve(config: Config, store: Store, draft_id: str, *, expect_hash: Optional[str] = None,
            via: str = "cli") -> Decision:
    record = store.record_decision(draft_id, "approved", via=via, expect_hash=expect_hash)
    log.append(config, "approval_decision", "operator",
               draft_id=draft_id, decision="approved", hash=record["hash"], via=via)
    return Decision(draft_id, "approved", record["hash"], record["at"], via)


def hold(config: Config, store: Store, draft_id: str, *, expect_hash: Optional[str] = None,
         via: str = "cli") -> Decision:
    """사후 거부 창을 닫고 사람 승인으로 돌린다. 막은 것이므로 시리즈도 승인 모드로 내려간다."""
    summary = preflight(store, draft_id, expect_hash or "")
    if summary["approval_mode"] != "veto":
        raise StoreError("사후 거부 창이 열린 초안이 아니다. 승인하기 전에는 발행되지 않는다")
    store.require_approval(draft_id)
    at = config.now().isoformat(timespec="seconds")
    log.append(config, "veto_hold", "operator", draft_id=draft_id, hash=summary["hash"], via=via)
    demoted = approval_mode.demote(config, store, summary["series"], "운영자가 거부 창에서 글을 보류했다", by="operator")
    return Decision(draft_id, "hold", summary["hash"], at, via, demoted=demoted)


def reject(config: Config, store: Store, draft_id: str, reason: str, *, drop: bool = False,
           keep_backlog: bool = False, expect_hash: Optional[str] = None, via: str = "cli",
           reason_kind: str = "content") -> Decision:
    if keep_backlog and not drop:
        raise StoreError("글감을 그대로 두는 것은 접을 때만 뜻이 있다 (--drop과 같이 쓴다)")
    if keep_backlog and store.status(draft_id) in HOLD_ONLY_STATUSES:
        # 이미 반려됐거나 작성 중인 초안: 반려 기록을 또 남기지 않고 보류만 한다
        if not (reason or "").strip():
            raise StoreError("접는 사유가 필요하다")
        reason = reason.strip()
        record = {"hash": store.content_hash(draft_id), "at": config.now().isoformat(timespec="seconds")}
        recorded = False
    else:
        record = store.record_decision(draft_id, "rejected", reason=reason, via=via, expect_hash=expect_hash,
                                       reason_kind=reason_kind)
        reason = record["reason"]
        recorded = True
    warnings: list[str] = []
    demoted = None
    if recorded and reason_kind == "content" and (store.approval_request(draft_id) or {}).get("mode") == "veto":
        demoted = approval_mode.demote(config, store, store.meta(draft_id)["series"],
                                       "운영자가 거부 창에서 글을 반려했다", by="operator")
    if drop:
        store.mark_held(draft_id, f"운영자가 접었다: {reason}")
        backlog_id = None if keep_backlog else store.meta(draft_id).get("backlog_id")
        if keep_backlog:
            pass  # 같은 글감을 다른 초안이 이어 쓴다
        elif not backlog_id:
            warnings.append("초안에 글감 ID가 없어 백로그는 그대로다")
        else:
            try:
                backlog.set_status(config, backlog_id, "blocked", note=f"접음({draft_id}): {reason}")
            except backlog.BacklogError as e:
                warnings.append(f"글감 {backlog_id}를 blocked로 바꾸지 못했다: {e}")
    log.append(config, "approval_decision", "operator", draft_id=draft_id, decision="rejected",
               hash=record["hash"], reason=reason, via=via, dropped=drop, backlog_kept=keep_backlog,
               decision_recorded=recorded)
    kind = "dropped" if drop else "rejected"
    cycle = None
    try:  # 기록과 글감 상태를 다 바꾼 뒤에 요청한다. 사이클이 바로 시작해도 새 상태를 본다
        cycle = ondemand.request(config, kind, draft_id)
    except OSError as e:
        warnings.append(f"사이클을 바로 돌리도록 요청하지 못했다: {e}")
    return Decision(draft_id, kind, record["hash"], record["at"], via, reason=reason,
                    warnings=tuple(warnings), cycle=cycle, backlog_kept=keep_backlog, demoted=demoted)


def next_step(decision: Decision) -> str:
    """결정 뒤에 무슨 일이 일어나는지. 디스코드 응답, #승인 메시지, review 출력이 같이 쓴다."""
    if decision.kind == "approved":
        return APPROVED_NEXT
    if decision.kind == "hold":
        return HOLD_NEXT
    what, lead = WHAT_NEXT[decision.kind], (DROPPED_NOTE if decision.kind == "dropped" else "")
    if decision.backlog_kept:
        what, lead = KEPT_NEXT, KEPT_NOTE
    cycle = decision.cycle or {}
    if cycle.get("status") == "requested":
        return f"{lead}사이클을 바로 돌린다. 1~2분 안에 {what} (임시 실행 {cycle['count']}/{cycle['limit']}회)."
    if cycle.get("status") == "capped":
        return f"{lead}오늘 임시 실행 {cycle['limit']}회를 다 썼다. 다음 14:00 사이클에서 {what}."
    return f"{lead}다음 14:00 사이클에서 {what}."


def result_text(title: str, decision: Decision) -> str:
    """결정이 난 #승인 메시지를 대신할 글. 명령 안내와 버튼은 없앤다."""
    where = "디스코드" if decision.via == "discord" else "Pi 명령"
    lines = [f"{HEADS[decision.kind]} — {title}",
             f"초안 `{decision.draft_id}` · 해시 `{decision.hash[:12]}` · {decision.at[:16].replace('T', ' ')} ({where})"]
    if decision.reason:
        lines.append(f"사유: {decision.reason}")
    lines.append(next_step(decision))
    return "\n".join(lines)


def _hold_buttons(config: Config, store: Store, decision: Decision) -> Optional[list[dict]]:
    if decision.kind != "hold":
        return None
    found = preview.current(config, store, decision.draft_id)
    return buttons.approval_components(decision.draft_id, decision.hash, found["urls"] if found else None)


def finish(config: Config, store: Store, decision: Decision, transport: Optional[Transport] = None) -> list[str]:
    """결정 뒤 정리. 실패해도 결정은 이미 기록됐으니 경고만 돌려준다."""
    warnings = list(decision.warnings)
    problem = approval_mode.alert(config, decision.demoted, transport)
    if problem:
        warnings.append(problem)
    try:
        preview.cleanup(config, store)
    except OSError as e:
        warnings.append(f"미리보기 폴더를 지우지 못했다: {e}")
    try:
        title = store.summary(decision.draft_id)["title"]
        notify.close_approval_message(config, store, decision.draft_id, decision.hash,
                                      "\n".join(filter(None, (
                                          result_text(title, decision),
                                          ai_review.line(store, decision.draft_id, decision.hash)))),
                                      transport=transport,
                                      # 보류한 글은 아직 결정이 남았으니 버튼을 다시 단다
                                      components=_hold_buttons(config, store, decision))
    except (notify.NotifyError, env.EnvError, StoreError, OSError) as e:
        warnings.append(f"디스코드 승인 요청 메시지를 고치지 못했다: {e}")
    return warnings
