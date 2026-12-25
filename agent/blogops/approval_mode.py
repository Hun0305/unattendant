"""발행 모드: 승인(required)과 사후 거부 창(veto) (docs/phase2.md 3.2·3.5).

- required  사람이 승인한 판만 발행한다
- veto      자동 심사를 통과한 판을 #승인에 알리고, 12시간 동안 사람이 막지 않으면 발행한다
모드는 시리즈마다 ops/huninn/approval-mode.json에 사람이 적는다(git에 남는다). 봇처럼 오래 떠 있는 프로세스도
새 값을 보도록 볼 때마다 읽는다. Huninn의 툴로는 바꿀 수 없다.
내려가는 것만 자동이다. state/approval-mode.json에 내린 기록이 있으면 설정이 veto여도 required로 본다.
다시 올리는 것은 사람이 한다: review mode --restore <시리즈>

확신이 없으면 모두 required로 간다. 파일이 깨졌거나 모르는 값이거나, 심사·미리보기·알림이 안 됐거나, 봇이 멈춰 있을 때다.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from . import ai_review, backlog, env, health, log, notify
from .config import SERIES, Config
from .fileio import read_json, state_lock, write_json
from .store import STATUS_LABELS, Store

MODES = ("required", "veto")
MAX_DRAFT_FAILURES = 2  # 같은 초안의 서로 다른 판이 심사에서 이만큼 불통과하면 보류한다
MAX_SERIES_FAILURES = 3  # 같은 시리즈에서 연달아 이만큼 불통과하면 모드를 내린다

BotState = Callable[[str], str]


def config_path(config: Config) -> Path:
    return config.root / "ops" / "huninn" / "approval-mode.json"


def state_path(config: Config) -> Path:
    return config.state_dir / "approval-mode.json"


def _demotions(config: Config) -> dict:
    data = read_json(state_path(config), {})
    if not isinstance(data, dict):
        raise ValueError("approval-mode.json이 객체가 아니다")
    return data


def configured(config: Config, series: Optional[str]) -> str:
    try:
        data = read_json(config_path(config), {})
        value = data.get(series) if isinstance(data, dict) else None
    except (OSError, ValueError):
        return "required"
    return value if value in MODES else "required"


def effective(config: Config, series: Optional[str]) -> str:
    try:
        if series in _demotions(config):
            return "required"
    except (OSError, ValueError):
        return "required"
    return configured(config, series)


def overview(config: Config) -> list[dict]:
    try:
        demoted = _demotions(config)
    except (OSError, ValueError) as e:
        demoted = {s: {"reason": f"내린 기록을 읽지 못했다: {e}"} for s in SERIES}
    return [{"series": s, "configured": configured(config, s), "effective": effective(config, s),
             "demoted": demoted.get(s)} for s in SERIES]


# ── 내리기와 되돌리기 ────────────────────────────────

def demote(config: Config, store: Store, series: str, reason: str, by: str = "huninn") -> Optional[str]:
    """시리즈를 required로 내린다. 새로 내렸으면 알릴 문장, 이미 내려가 있으면 None.
    state/는 공개 레포로 커밋되니 reason에 미발행 초안 ID를 넣지 않는다. 알림은 부른 쪽이 보낸다 (디스코드 버튼은 3초 안에 응답해야 해서 여기서 네트워크를 쓰지 않는다)."""
    with state_lock(config):
        try:
            data = _demotions(config)
        except (OSError, ValueError):
            data = {}
        fresh = series not in data
        if fresh:
            data[series] = {"at": config.now().isoformat(timespec="seconds"), "reason": reason, "by": by}
            write_json(state_path(config), data)
    # 이미 열린 거부 창도 닫는다. 남은 글은 사람이 승인해야 나간다
    waiting = [d["draft_id"] for d in store.list_drafts()
               if d["series"] == series and d["status"] == "awaiting_approval" and d["approval_mode"] == "veto"]
    for draft_id in waiting:
        store.require_approval(draft_id)
    if not fresh:
        return None
    log.append(config, "approval_mode_demoted", by, series=series, reason=reason, waiting=waiting)
    return (f"`{series}` 시리즈를 승인 모드로 되돌렸다. 이유: {reason}. "
            + (f"기다리던 글({', '.join(waiting)})은 승인해야 나간다. " if waiting else "")
            + f"다시 올리기: `review mode --restore {series}`")


def restore(config: Config, series: str) -> bool:
    """사람만 부른다 (review mode --restore). 내린 기록을 지운다."""
    with state_lock(config):
        data = _demotions(config)
        if data.pop(series, None) is None:
            return False
        write_json(state_path(config), data)
    log.append(config, "approval_mode_restored", "operator", series=series, mode=configured(config, series))
    return True


def alert(config: Config, message: Optional[str], transport=None) -> Optional[str]:
    """모드가 내려갔다고 #긴급에 알린다. 못 알리면 경고 문장을 돌려준다 (모드는 이미 내려갔다)."""
    if not message:
        return None
    try:
        notify.notify_human(config, "critical", message, transport=transport)
    except (notify.NotifyError, env.EnvError, OSError) as e:
        return f"모드가 내려간 것을 알리지 못했다: {e}"
    return None


# ── 발행 허가 ────────────────────────────────────────

def authorize(config: Config, store: Store, draft_id: str,
              bot_state: Optional[BotState] = None) -> tuple[Optional[str], str]:
    """(근거, 안 되는 이유). 근거는 발행 기록의 approval 값이다: operator, veto-window. 발행할 수 없으면 None."""
    status = store.status(draft_id)
    if status == "approved":
        return "operator", ""
    refused = f"사람이 승인했거나 거부 창이 끝난 그 버전만 발행할 수 있다 (지금: {STATUS_LABELS[status]})"
    if status != "awaiting_approval":
        return None, refused
    request = store.approval_request(draft_id) or {}
    if request.get("mode") != "veto" or not request.get("publish_after"):
        return None, refused
    if effective(config, store.meta(draft_id).get("series")) != "veto":
        return None, "이 시리즈는 승인 모드다. 사람이 승인해야 발행한다"
    if config.now() < datetime.fromisoformat(request["publish_after"]):
        return None, f"거부 창이 아직 열려 있다 ({request['publish_after']}까지)"
    if (bot_state or health.unit_state)(health.BOT_UNIT) != "active":
        return None, "디스코드 봇이 멈춰 있어 사람이 막을 수 없다. 봇이 다시 돌거나 사람이 승인해야 발행한다"
    return "veto-window", ""


# ── 승인 요청 ────────────────────────────────────────

def request_approval(config: Config, store: Store, draft_id: str, *, transport=None, previewer=None, runner=None,
                     bot_state: Optional[BotState] = None) -> dict:
    series = store.meta(draft_id).get("series")
    if effective(config, series) != "veto":
        result = notify.request_approval(config, store, draft_id, transport=transport, previewer=previewer)
        # 요청을 보낸 뒤에 심사한다. 결과는 돌려주지 않는다 (그림자 기간, docs/phase2.md 3.4)
        ai_review.shadow(config, store, draft_id, runner=runner)
        return result

    if store.status(draft_id) != "ready":  # 심사(쿼터)를 쓰기 전에 거른다. 오류 문장은 store가 만든다
        store.record_approval_request(draft_id, mode="veto")
    review = ai_review.enforce(config, store, draft_id, runner=runner)
    if review and review["verdict"] == "fail":
        return _failed(config, store, draft_id, series, review, transport)
    bot_ok = (bot_state or health.unit_state)(health.BOT_UNIT) == "active"
    result = notify.request_approval(config, store, draft_id, transport=transport, previewer=previewer,
                                     veto=bool(review) and bot_ok)
    if not review:
        result["warnings"].append("자동 심사를 하지 못해 사람 승인으로 요청했다")
    elif not bot_ok:
        result["warnings"].append("디스코드 봇이 멈춰 있어 사람 승인으로 요청했다")
    return result


def _failed(config: Config, store: Store, draft_id: str, series: str, review: dict, transport) -> dict:
    failures = ai_review.draft_failures(store, draft_id)
    hold = failures >= MAX_DRAFT_FAILURES
    warnings = []
    if hold:
        reason = f"자동 심사 불통과 {failures}번: {' / '.join(review['reasons'])}"
        store.mark_held(draft_id, reason)
        backlog_id = store.meta(draft_id).get("backlog_id")
        if backlog_id:
            try:
                backlog.set_status(config, backlog_id, "blocked", note=f"보류({draft_id}): {reason}")
            except backlog.BacklogError as e:
                warnings.append(f"글감 {backlog_id}를 blocked로 바꾸지 못했다: {e}")
    if ai_review.series_failures(store, series) >= MAX_SERIES_FAILURES:
        message = demote(config, store, series, f"자동 심사 불통과가 {MAX_SERIES_FAILURES}번 이어졌다")
        problem = alert(config, message, transport)
        if problem:
            warnings.append(problem)
    return {"draft_id": draft_id, "requested": False, "held": hold,
            "review": {k: review[k] for k in ("verdict", "topic_score", "reasons", "unsupported_claims")},
            "warnings": warnings,
            "next": ("보류됐다. 이 초안은 더 고치지 않는다. 오늘은 새 초안을 쓰지 않는다" if hold else
                     "자동 심사에 걸려 승인을 요청하지 않았다. reasons를 보고 update_draft로 고친 뒤 "
                     "check_quality → polish_draft → request_approval을 한 번만 더 한다")}
