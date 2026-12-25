# blogops 설계 (Phase 1)

blogops는 Huninn이 시스템을 건드리는 유일한 통로다. Python 라이브러리와, 그것을 툴로 내보이는 MCP 서버(stdio)로 이뤄진다. Huninn(`claude -p`)은 기본 도구 없이 blogops 툴만 쓸 수 있고(`ops/huninn/settings.json`), 품질·승인·발행 한도 같은 조건은 전부 blogops가 서버 쪽에서 검사한다.

이 문서는 Phase 1에서 만드는 범위와 파일 형식을 정한다. 설계 근거는 [architecture.md](architecture.md)(툴 스펙, 가드레일), 승인에 관한 결정은 [todo.md](todo.md) Phase 1 "먼저 정할 것"에 있다.

## 1. 하루 사이클

systemd 타이머가 매일 14:00(KST)에 `claude -p`를 한 번 돌린다. 엔진은 Antigravity CLI(Gemini)로도 바꿀 수 있게 만드는 중이다([engines.md](engines.md), 2026-10-22). Huninn이 따를 순서는 시스템 프롬프트(`ops/huninn/prompt.md`, 공개)에 적는다.

1. **상태 점검**: `get_system_health`. 이상이 있으면 `notify_human`으로 알리고 새 글은 쓰지 않는다.
2. **승인된 초안 발행**: `list_drafts`에서 승인된 초안이 있으면 `publish_post` → `request_indexing`. 이어서 영어판이 없는 글에 `get_post` → `add_english` → `request_indexing`(5절 뒤 "영어판 붙이기").
3. **반려된 초안 고치기**: `get_approval_status`로 반려 사유를 읽고 `update_draft` → `check_quality` → `request_approval`.
4. **새 초안**: 승인을 기다리는 초안이 없을 때만 쓴다. `get_strategy`, `get_backlog`, `read_record`, `get_git_log`로 글감과 재료를 고르고(쓸 수 있는 글감 `idea`가 3개 미만이면 먼저 글감을 채운다: 13절) `create_draft` → `check_quality`(실패하면 최대 2번 고친다) → `request_approval`. 일요일에는 `get_week_summary`로 주간 보고서를 쓴다(한국어만 승인받는다).
5. **마무리**: 그날 한 일을 `notify_human`(info)으로 #일일요약에 보낸다.

사람은 #승인 알림의 [미리보기]로 발행될 모습 그대로 글을 읽고, 버튼으로 승인·반려·접기를 한다(11절). 폰이 아니어도 Pi에서 `review` 명령으로 같은 결정을 할 수 있다(4절). 승인한 글은 다음 날 14:00 사이클에서 발행된다. 14:00에 초안이 오면 그날 편할 때 승인하는 흐름이다. 반려하거나 접으면 14:00을 기다리지 않고 사이클을 바로 한 번 더 돌린다(하루 5회까지, 12절).

blogops가 강제하는 한도:

| 한도 | 값 | 이유 |
| --- | --- | --- |
| 승인 대기 초안 | 1개 | 사람이 바쁘면 초안이 쌓이지 않고 멈춘다 |
| 발행 | 하루 1편 (KST) | architecture.md 가드레일 |
| 사이클당 툴 호출 | 60회 | `claude -p`에 턴 수 제한 옵션이 없다 (2.1.289 확인) |
| 품질 검사 | 초안당 3번 실패하면 보류 | 보류하면 #긴급으로 알린다 |
| 사이클 실행 시간·메모리 | 30분, `MemoryMax` | systemd가 강제한다 |
| 반려·접기 직후 임시 실행 | 하루 5회 (KST) | 반려 → 재작성 → 반려가 되풀이되며 구독 한도를 쓰는 일을 막는다 (12절) |

## 2. 툴 (Phase 1, 22개)

| 영역 | 툴 | 입력 | 하는 일 | 권한 |
| --- | --- | --- | --- | --- |
| 관측 | `get_system_health` | 없음 | 디스크 여유, CPU 온도, 업타임, 사이트 응답, 마지막 빌드 결과(`problems`: 사이클을 멈춘다). 디스코드 봇 상태, Pi 상태 파일 갱신, 지난 사이클 실패(`notices`: 알리기만 하고 계속한다, 2026-10-27) | read |
| 기획 | `get_strategy` | 없음 | `state/strategy.md`와 지난 반려 사유(`rejections`: 모든 초안, 최근 20건, 반려한 판의 제목). 사이클마다 기억 없이 깨어나므로 다른 초안에서 받은 반려도 쓰기 전에 보게 한다 (2026-10-27) | read |
| 기획 | `get_backlog` | 상태(선택) | `state/backlog.json`의 글감 | read |
| 기획 | `manage_backlog` | 추가·수정, 항목 | 글감 추가, 상태·메모 변경 (삭제 대신 `dropped`와 이유). Huninn이 더하는 글감은 `sources`가 필수이고 `read_record`로 읽을 수 있는 경로나 `git:<해시>`여야 한다. `idea`가 8개면 더 받지 않는다 | write |
| 기획 | `list_posts` | 시리즈(선택) | 발행된 글의 슬러그, 제목, 날짜, 시리즈 | read |
| 기획 | `search_posts` | 검색어 | 제목·본문이 비슷한 기존 글 (중복 확인용) | read |
| 기획 | `read_record` | 경로(없으면 목록) | 허용 목록에 있는 공개 기록만 읽는다: `docs/*.md`, `ops/README.md`, `site/README.md`, `experiments/README.md`, `experiments/results/*/summary.csv` | read |
| 기획 | `get_git_log` | 레포(ops·site), 기간, 개수 | 커밋 메시지만 (변경 내용 제외) | read |
| 초안 | `create_draft` | 백로그 ID, 슬러그, 제목, 요약, 시리즈, 태그, 본문(ko, en), 출처 | 초안 폴더 생성 | write |
| 초안 | `update_draft` | 초안 ID, 바꿀 내용, 고친 이유 | 초안 수정. 품질·승인 기록은 무효가 된다 | write |
| 초안 | `list_drafts` | 없음 | 초안과 상태 | read |
| 초안 | `get_draft` | 초안 ID | 언어별 제목·요약·태그·본문, 출처, 그림 파일, 상태, 마지막 품질 검사와 반려 사유. 반려된 초안을 고치기 전에 읽는다 (2026-10-27 추가) | read |
| 초안 | `check_quality` | 초안 ID | 통과 여부, 문제 목록 (6절) | read |
| 초안 | `polish_draft` | 초안 ID | 한국어판 제목·요약·본문을 agy(Gemini)에 넘겨 다듬은 판을 받고 원본과 대조한다 (14절, 2026-12-01) | write |
| 승인 | `request_approval` | 초안 ID | 초안 미리보기를 빌드하고, #승인에 요약, 미리보기 링크, 승인·반려·접기 버튼을 보낸다 (11절). 미리보기를 못 만들어도 승인 요청은 간다. 다듬기를 켜 두면 다듬기 결정이 있어야 한다 (14절) | write |
| 승인 | `get_approval_status` | 초안 ID | 상태(대기·승인·반려), 반려 사유 | read |
| 발행 | `publish_post` | 초안 ID | 5절의 검사와 발행 | gated |
| 발행 | `get_post` | 슬러그, 언어(기본 ko) | 발행된 글의 제목·요약·태그·본문·출처·그림 파일. 영어판을 쓰려고 한국어판을 읽는다 | read |
| 발행 | `add_english` | 슬러그, 제목, 요약, 태그, 본문 | 발행된 한국어판에 영어판을 붙인다. 승인 없이 올라가는 대신 검사를 통과해야 한다 (5절 뒤) | gated |
| 발행 | `request_indexing` | URL 목록 | IndexNow 색인 요청 (Bing·네이버) | write |
| 보고 | `get_week_summary` | 주(선택) | 한 주의 발행, 승인·반려와 사유, 품질 검사 결과, 사이클 비용(추정) | read |
| 보고 | `notify_human` | 수준(info·warn·critical), 메시지 | 디스코드 #일일요약·#긴급 | write |

- **승인과 반려는 툴이 아니다.** 사람만 쓰는 `review` 명령이다(4절). Huninn이 자기 글을 승인할 길이 없다.
- **architecture.md의 21개 중 Phase 1에서 만들지 않는 것**: `update_strategy`(전략은 사람이 고치고 Huninn은 주간 보고서에서 제안한다), `get_site_stats`·`get_search_stats`·`get_trends`·실험 3개·`queue_naver_digest`(Phase 2), `unpublish_post`(사람이 직접 한다).
- **새로 생기는 것**: `get_backlog`, `read_record`, `get_git_log`, `list_drafts`, `get_draft`, `update_draft`, `get_week_summary`, `get_post`, `add_english`, `polish_draft`. 이 설계가 확정되면 architecture.md 툴 표에 반영한다.

## 3. 파일

```
state/
├── strategy.md, backlog.json     공개 (git)
├── drafts/<초안ID>/               비공개
│   ├── index.ko.md               Hugo 글 형식 그대로 (front matter + 본문)
│   ├── index.en.md               영어판이 있을 때 (주간 보고서는 필수, 운영기도 쓴다)
│   ├── *.svg, *.png, *.jpg, *.webp  글에 넣는 그림 (운영자가 이 폴더에 넣는다. 2026-10-12)
│   ├── history/<해시12자>/        고치기 전 판의 index.*.md (update_draft가 남긴다. review diff용, 2026-10-27)
│   └── meta.json                 상태, 품질 검사 기록, 승인 요청 기록(디스코드 메시지 위치), 미리보기 토큰, 고친 이력, 초안을 쓴 모델
├── approvals/<초안ID>.json        비공개. 사람의 승인·반려 기록 (결정한 곳 via: cli·discord)
└── previews/<토큰>/               비공개. 승인 대기 초안을 사이트 전체와 함께 빌드한 미리보기 (11절)
logs/
├── YYYY-MM-DD.jsonl              비공개. 툴 호출과 결정 (하루 한 파일)
├── cycles.jsonl                  비공개. 사이클별 소요 시간과 비용(추정)
└── .cycle-request                반려·접기 직후 사이클을 돌려 달라는 요청 (12절). 서비스가 시작하며 지운다
```

- **초안 ID**: `YYYYMMDD-<슬러그>` (예: `20261008-naming`).
- **초안 상태**: `writing` → `ready`(품질 통과) → `awaiting_approval` → `approved` 또는 `rejected` → `published`. 반려되면 고쳐서 다시 `writing`부터. 품질 검사를 3번 실패하면 `held`.
- **해시**: 초안 폴더의 글 파일(`index.*.md`)과 그림 파일을 이름 순으로 이어 붙인 SHA-256. 그림이 없는 초안의 해시는 그림 기능이 생기기 전과 같다. 품질 통과와 승인을 모두 이 해시와 함께 기록하고, 발행 직전에 다시 계산해 대조한다.

`state/approvals/20261008-naming.json` 예시:

```json
{
  "draft_id": "20261008-naming",
  "decisions": [
    {"at": "2026-10-08T12:10:00+09:00", "decision": "rejected", "hash": "a3f9…", "reason": "탈락 후보를 고른 이유가 빠졌다"},
    {"at": "2026-10-09T13:02:00+09:00", "decision": "approved", "hash": "7c21…"}
  ]
}
```

## 4. 사람용 명령: `review`

```bash
review list                    # 승인 대기·반려·보류 초안
review show <초안ID>            # 본문 경로, 요약, 품질 검사 결과, 고친 이력, 미리보기 주소
review status                   # 한눈에: 마지막 사이클(연속 실패), 상태 점검 problems·notices, Pi, 처리할 초안. 2026-10-27
review diff <초안ID> [--en]     # 지난 반려 판과 지금 판의 차이 (반려가 없으면 첫 판과). 2026-10-27
review receipts                 # 발행 기록(receipt)이 없는 발행 글의 기록을 남은 기록으로 만들어 보인다. 파일은 고치지 않는다. 2026-10-27
review preview <초안ID>         # 승인 대기 초안의 미리보기를 (없으면) 만들고 주소를 보인다
review approve <초안ID>         # 지금 해시로 승인을 기록한다
review reject <초안ID> "사유"   # 반려를 기록한다. 사유는 필수
review reject <초안ID> "사유" --drop   # 접기: 반려 + 보류 + 글감 blocked (이 주제는 그만)
review reject <초안ID> "사유" --drop --keep-backlog   # 이 초안만 접고 글감은 그대로. 2026-12-01
```

- `approve`는 품질 검사를 통과한 해시와 지금 해시가 같을 때만 기록된다. 통과 뒤에 파일이 바뀌었으면 거부한다.
- 반려만 하면 Huninn이 다음 사이클에 같은 글을 고친다. 글감 자체를 그만두려면 `--drop`(디스코드의 [접기])을 쓴다. 초안은 `held`가 되어 더 고치지 않고, 백로그 글감은 `blocked`로 바뀐다.
- 같은 글감을 다른 초안이 이어 쓰고 있으면(예: 시리즈를 바꿔 다시 쓴 판) `--drop --keep-backlog`로 이 초안만 접는다. 글감은 그대로 둔다. 이미 반려됐거나 작성 중인 초안도 접을 수 있고, 이때는 반려 기록을 더 남기지 않고 보류만 한다(로그 `decision_recorded: false`). 디스코드 버튼에는 없다.
- 승인·반려는 로그에 남긴다. 반려를 "사람 개입"으로 셀지는 집계 방식을 정할 때 함께 정한다.

## 5. 발행 흐름 (`publish_post`)

1. 품질 통과 해시가 지금 해시와 같은지 확인한다.
2. 승인 해시가 지금 해시와 같은지 확인한다. 다르면 거부하고 다시 승인을 요청하게 한다.
3. 오늘(KST) Huninn이 발행한 글이 없는지 확인한다.
4. 초안을 `site/content/posts/<슬러그>/`로 복사하고 `date`를 지금 시각으로 넣는다. 그림 파일도 같은 폴더로 복사한다. 이어서 사이트의 `scripts/og-card.py`로 제목이 든 링크 미리보기 카드(`cover.ko.png`)를 만든다(시스템 파이썬의 Pillow, 운영자가 초안에 `cover` 그림을 넣었으면 건너뛴다). 못 만들면 경고만 하고 기본 카드가 붙는다. 영어판을 붙일 때(`add_english`)도 한국어판 카드가 있으면 `cover.en.png`를 만든다 (2026-10-27).
   발행 기록 `receipt`도 front matter에 넣는다(2026-10-27): 사이클 ID, 초안 작성 시각, 품질 검사 횟수, 운영자 반려 횟수, 승인 시각, 발행하는 순간의 CPU 온도·메모리. 사이트가 글 하단 "발행 기록"으로 보인다. 비공개 기록에서 날짜와 횟수만 꺼내고 반려 사유 같은 내용은 넣지 않는다.
5. Hugo를 임시 폴더에 먼저 빌드하고, 성공하면 실제 `public/`을 빌드한다. 실패하면 복사한 글을 지우고 에러를 돌려준다.
6. 사이트 레포에 커밋하고 push한다. 작성자는 `Huninn`, 메시지는 `content(ai): <제목>`.
7. 공개 URL을 요청해 200과 제목을 확인한다. 확인되지 않으면 발행 실패로 기록하고 #긴급으로 알린다.
8. 초안을 `published`로, 백로그 항목도 `published`로 바꾼다.

### 영어판 붙이기 (`add_english`)

운영자는 한국어판만 승인한다(전략 v4). 영어판은 발행 직후 Huninn이 `get_post`로 한국어판을 읽고 써서 올린다. 사람 승인이 없는 대신 아래를 지킨다.

1. 사이트에 Huninn이 발행한 한국어판이 있고 영어판은 아직 없다. `author: human` 글은 거부한다.
2. `date`, `series`, `sources`는 한국어판에서 그대로 가져온다. Huninn은 제목, 요약, 태그, 본문만 쓴다.
3. 영어판 검사: 본문 500자 이상, h1 없음, 숫자가 있으면 출처, 링크한 파일 존재, 그림 파일 존재와 caption·alt, 내부 IP·MAC·이메일, gitleaks. 실패하면 파일을 쓰지 않고 문제 목록을 돌려준다.
4. 임시 빌드 → 실제 빌드 → 커밋(작성자 Huninn, `content(ai): <영어 제목> (영어판)`) → push → `/en/posts/<슬러그>/` 확인. 실패하면 되돌린다.
5. 하루 발행 한도(1편)에는 세지 않는다. 새 글이 아니라 같은 글의 다른 언어판이기 때문이다.
6. 실패한 날은 영어판 없는 글로 남고, 다음 사이클이 가장 오래된 것부터 다시 붙인다.

IndexNow 키 파일은 사이트 루트에 공개로 둔다(IndexNow가 요구하는 방식이라 비밀값이 아니다).

**Phase 2 주의**: 실제 빌드는 `--cleanDestinationDir`로 `public/`을 비우고 다시 만든다. 상태 띠용 `status.json`을 `public/`에 쓰면 발행할 때마다 지워지므로, `/run/huninn/status.json`(RAM)에 쓰고 Caddy가 `/status.json`으로 내준다 ([status.md](status.md), 2026-10-14).

## 6. 품질 검사 (Phase 1)

자동으로 확인할 수 있는 것만 본다. 사실이 맞는지는 사람이 승인할 때 본다.

- **front matter**: `title`, `description`, `series`, `tags`가 있다. `author: human`, `sponsored`, `date`는 없다(`date`는 발행할 때 넣는다).
- **시리즈**: Phase 1은 `ops-log`, `weekly-report`만. 영어판은 초안 검사 대상이 아니다. 한국어판이 발행된 뒤 붙인다(5절 뒤).
- **분량**: 본문 1,000자 이상 6,000자 이하.
- **출처**: 본문에 숫자가 있으면 `sources`가 1개 이상. 우리 레포를 가리키는 링크는 그 파일이 실제로 있는지 확인한다. 이 블로그 글로 가는 링크(`/posts/<슬러그>/`, `/en/posts/…`, 전체 주소)는 그 언어판이 발행돼 있는지 확인한다(2026-10-27, 영어판 검사도 같다).
- **금지 내용**: gitleaks(`ops/gitleaks.toml`)로 비밀값, 정규식으로 내부 IP·MAC 주소.
- **중복**: 같은 슬러그가 없고, 기존 글과 제목이 거의 같지 않다.
- **빌드**: 임시 폴더에서 Hugo 빌드가 된다.
- **그림** (2026-10-12): 본문에 `{{< fig src="…" caption="…" >}}`를 쓰면 같은 이름의 파일이 초안 폴더에 있어야 하고, 본문에서 쓰지 않는 그림 파일은 없어야 한다. `caption`(누가 만들었는지, 남의 그림이면 출처와 라이선스)은 필수, SVG가 아닌 그림은 `alt`도 필수다. `by`(누가 만든 그림인지: `ai`·`human`·`capture`·`pd`·`licensed`)도 필수다. 사이트가 이 값으로 글 하단에 "그림 출처"를 만든다(2026-10-27, site/README.md "그림"). 영어판(`add_english`)의 `by`는 한국어판과 같아야 한다. 파일 하나는 200KB 이하. SVG는 본문에 그대로 들어가므로 `<script>`, `<foreignObject>`, `on…=` 속성, `javascript:`, 외부 주소 참조가 있으면 실패한다. 그림 파일의 해시도 승인에 포함돼서 승인 뒤 파일을 바꾸면 발행이 거부된다. Huninn은 그림을 만들거나 받을 수 없으므로 지금은 운영자가 파일을 넣고 Huninn이 아니라 운영자가 본문에 `fig`를 쓴다(전략 "시각자료")

## 7. 운영 위치: 작업실과 매장 분리 (2026-10-07 결정)

같은 GitHub 레포 두 개를 Pi 안에 두 번 clone해서, 사람이 쓰는 작업실과 Huninn이 쓰는 매장을 나눈다. GitHub 레포는 지금처럼 두 개다.

| | 운영 레포 (`Hun0305/unattendant`) | 사이트 레포 (`Hun0305/unattendant.dev`) |
| --- | --- | --- |
| 작업실 (사람, 개발 세션) | `~/unattendant` | `~/unattendant/site` |
| 매장 (Huninn) | `~/unattendant/live` | `~/unattendant/live/site` |

**왜**: 한 폴더를 같이 쓰면 (1) Huninn의 push에 사람이 아직 push하지 않은 커밋이 같이 올라가고, (2) 고치는 중인 템플릿으로 Huninn이 사이트를 빌드해 그대로 공개되고, (3) 같은 파일을 동시에 고칠 수 있다. 나누면 실제 사이트에는 GitHub main에 올라간 것만 나간다.

**누가 무엇을 push하나** (양쪽 모두 각 레포의 `main`)

| | 운영 레포 | 사이트 레포 |
| --- | --- | --- |
| 사람 (작업실) | 문서, blogops 코드, ops 설정 | 템플릿, CSS, 고정 페이지 |
| Huninn (매장) | `state/` 변경 | 새 글 (`content/posts/`) |

- **파일 주인**: `state/`와 `site/content/posts/`는 Huninn, 나머지는 사람. 같은 파일을 양쪽에서 고치지 않는다.
- **동기화**: Huninn은 사이클을 시작할 때 두 레포를 `git pull --ff-only`로 받고, 사이트가 바뀌었으면 다시 빌드한다. 운영 레포가 바뀌었으면 사이클 프로세스를 새 코드로 다시 띄운다(`cycle.reexec`, 같은 PID로 `os.execv`). 이미 불러온 `cycle.py`는 pull 뒤에도 옛 판이라, 머지 직후 첫 사이클이 옛 모델·제한으로 돈 일이 있었다(2026-12-01). 다시 뜬 프로세스는 받은 결과(`HUNINN_CYCLE_PULLED`)를 이어받아 pull을 되풀이하지 않고, `cycles.jsonl`에 `restarted: true`를 남긴다. 사람은 작업실에서 작업을 시작할 때 `git pull`을 먼저 한다.
- **push가 겹치면**: 늦은 쪽이 거절된다. Huninn은 `git pull --rebase` 후 한 번 더 push하고, 그래도 실패하면 #긴급으로 알린다.
- **구분**: deploy key는 레포마다 하나라 양쪽이 같은 키로 push한다. 누가 했는지는 커밋 작성자(`Huninn` / `Hun0305`)로 구분한다.
- **Caddy**: `~/unattendant/live/site/public`을 서빙하도록 경로를 바꾼다.
- **비밀값**: 레포 밖 `~/.config/huninn/huninn.env`(600)로 옮겨, 두 폴더 어디에도 두지 않는다.
- **settings.json**: `claudeMdExcludes`에 `~/unattendant/live`의 `CLAUDE.md`를 더한다.
- **매장 폴더도 pre-commit 훅을 거친다.** Huninn의 커밋도 비밀키 검사를 받는다.

## 8. 코드 구조

```
agent/
├── pyproject.toml        Python 3.13, 의존성은 MCP Python SDK(mcp), 봇은 선택(`.[bot]`: discord.py)
├── blogops/
│   ├── config.py         경로, 한도, 환경변수
│   ├── store.py          초안·승인·백로그 파일, 해시
│   ├── records.py        공개 기록 읽기(허용 목록), git log
│   ├── quality.py        품질 검사
│   ├── publish.py        발행
│   ├── notify.py         디스코드 메시지 (봇 REST API). #승인 메시지에 미리보기 링크와 버튼을 붙이고, 결정이 나면 그 메시지를 결과로 고친다
│   ├── preview.py        승인 대기 초안의 미리보기 빌드 (11절)
│   ├── buttons.py        #승인 버튼 형식 (custom_id, components). discord.py 없이 쓴다
│   ├── decisions.py      승인·반려·접기. review 명령과 봇이 같이 쓴다
│   ├── ondemand.py       반려·접기 직후 사이클을 바로 돌려 달라는 요청 (12절)
│   ├── bot.py            디스코드 봇(상주). 버튼 클릭을 decisions에 넘긴다. discord.py 필요
│   ├── indexnow.py
│   ├── log.py            JSONL 기록, 사이클당 툴 호출 수
│   ├── server.py         MCP 서버. 툴은 위 모듈을 부르기만 한다
│   └── review.py         사람용 review 명령
└── tests/
ops/huninn/
├── prompt.md             하루 사이클 지시 (공개)
├── mcp.json              서버 이름 blogops (settings.json 허용 규칙 mcp__blogops와 맞춘다)
└── run-cycle.sh          claude -p 실행, 비용 기록
ops/systemd/huninn-cycle.service, huninn-cycle.timer, huninn-cycle-now.path, huninn-bot.service
ops/caddy/Caddyfile   :8080 공개 사이트, :8081 미리보기
```

가상환경은 `agent/.venv`(git 제외)에 둔다.

## 9. 만드는 순서

1. `store`, `review`와 테스트. 사람 쪽 승인 흐름부터 만든다.
2. `records`, `quality`
3. `publish`. 먼저 임시 사이트 사본으로 시험한다.
4. `notify`, `indexnow`, `log`
5. MCP 서버, `mcp.json`, `run-cycle.sh`, `prompt.md`. 손으로 한 번 돌려 초안과 승인 요청까지 확인한다.
6. 운영 위치 분리(7절)와 타이머
7. Huninn의 첫 글 → 게이트 2 시작
8. 폰에서 읽고 승인하기: 미리보기 페이지와 디스코드 버튼 (11절)
9. 반려·접기 직후 사이클을 바로 돌리기 (12절)

## 10. 결정 사항

1. ~~운영 위치 분리~~ 결정 (2026-10-07): 작업실 `~/unattendant`와 매장 `~/unattendant/live`로 나눈다 (7절)
2. ~~발행 시점~~ 결정 (2026-10-07): 승인한 다음 날 사이클에서 발행한다
3. ~~사이클 시각~~ 결정 (2026-10-07): 매일 14:00(KST). 운영자가 오전에는 깨어 있지 않은 날이 많아서

## 11. 폰에서 읽고 승인하기 (2026-10-13)

승인은 Pi의 `review` 명령으로만 할 수 있었다. 운영자가 폰에서 글을 읽고 바로 승인·반려할 수 있게, #승인 메시지에 **미리보기 링크**와 **버튼**을 붙인다. 두 부분이다: 읽는 쪽(미리보기 페이지)과 결정하는 쪽(디스코드 봇).

```
request_approval ─▶ Hugo로 초안을 포함한 사이트 전체를 빌드 ─▶ state/previews/<토큰>/
                 ─▶ #승인 메시지: [미리보기] [영어판] [승인] [반려] [접기]
폰 ─▶ https://preview.unattendant.dev/<토큰>/posts/<슬러그>/
        └ Cloudflare 터널 ─▶ Caddy :8081 (읽기 전용 file_server)
폰 ─▶ 버튼 ─▶ 디스코드 ─▶ huninn-bot.service ─▶ decisions.py ─▶ state/approvals/
```

### 미리보기 페이지 (`preview.py`)

- **실제 사이트 그대로**: 초안을 `content/posts/<슬러그>/`에 넣고 사이트 전체를 빌드한다. 글꼴, 다크 모드, 그림, 메뉴 이동이 발행된 모습과 같다. 한국어와 영어판을 둘 다 굽는다. 빌드는 1초 안팎이다. `--minify`는 쓰지 않는다(HTML minify가 `<body>`를 지워 "미승인 초안" 띠를 넣을 수 없다). 띠는 초안 페이지에만 들어간다.
- **접근 통제는 토큰 주소**: 폴더 이름이 `secrets.token_hex(20)`(160비트)이다. 주소를 아는 사람만 읽는다. 토큰은 `meta.json`(비공개)에 두므로 `.env`에 새 비밀값이 생기지 않는다. 로그인은 없다. 더 막고 싶으면 Cloudflare Access를 `preview.unattendant.dev`에 겹치면 된다(코드 변경 없음).
- **지금 버전만**: 승인 대기 초안의 지금 버전에만 미리보기가 있다. 내용이 바뀌어 해시가 달라지면 새 토큰이 나오고 옛 폴더는 지운다. 결정(승인·반려·접기)이 나면 바로 지운다. 링크가 보여 주는 내용과 승인 버튼이 승인할 내용은 늘 같은 버전이다.
- **Caddy `:8081`**: 폴더 목록을 보여 주지 않고(`/`는 404), 점으로 시작하는 이름과 상위 경로는 내주지 않는다. 읽기 전용이다(POST 405). 모든 응답에 `X-Robots-Tag: noindex`, `Cache-Control: no-store`, `Referrer-Policy: no-referrer`를 붙이고 `/robots.txt`는 전체 차단이다. 사이트 CSS가 `/fonts/…`를, 상태 띠가 `/status.json`을 절대 경로로 부르므로 이 둘만 공개 사이트 폴더에서 그대로 내준다.
- **비공개 폴더**: `state/previews/`는 `.gitignore`와 pre-commit 훅이 막는다. `sync.commit_state`가 `git add -- state`를 하므로 이 보호가 없으면 미완성 글이 공개 레포에 올라간다.
- **Huninn에게는 주소를 돌려주지 않는다**: 토큰이 든 주소는 열쇠라서 디스코드 #승인으로만 간다. `request_approval`은 `preview: true/false`만 돌려준다.
- **실패해도 막지 않는다**: 빌드가 실패하면 승인 요청은 그대로 가고, 메시지에 미리보기를 못 만들었다는 말과 `review preview` 안내가 붙는다.

### 디스코드 버튼 (`bot.py`, `buttons.py`, `decisions.py`)

| 버튼 | 누르면 |
| --- | --- |
| 미리보기, 영어판 | 링크 버튼. 브라우저로 미리보기 페이지가 열린다 |
| 승인 | 나만 보이는 확인 메시지 [승인 확정] [취소]. 확정하면 승인이 기록된다 |
| 반려 | 사유 입력창. 제출하면 반려가 기록되고, Huninn이 다음 사이클에 사유를 읽고 고친다 |
| 접기 | 사유 입력창. 제출하면 반려 + 초안 보류 + 글감 `blocked` (이 주제는 그만) |

- **게이트웨이 방식**: 봇이 디스코드로 먼저 연결을 열어서 포트도, 공개 주소도 필요 없다. 권한 인텐트는 쓰지 않는다(`Intents(guilds=True)`뿐). 버튼 `custom_id`가 `bo:<동작>:<초안ID>:<해시12자>`라 봇이 다시 떠도 이전 메시지의 버튼이 그대로 동작한다.
- **사칭 방지**: 모든 클릭, 확인, 사유 제출에서 `DISCORD_OWNER_ID`와 클릭한 사람의 ID를 대조한다. 다르면 거부하고 `approval_denied`를 기록한다.
- **해시 대조**: 버튼에 든 해시가 초안의 지금 해시와 다르면 거부한다. 확인 창을 오래 두거나 오래된 메시지의 버튼을 눌러도 새 내용을 승인하지 못한다. 기록 단계(`Store.record_decision(expect_hash=…)`)에서도 잠금 안에서 한 번 더 비교한다.
- **같은 기록**: 승인·반려는 `review` 명령과 같은 `decisions.py`를 거친다. 어디서 했는지만 `via`(cli·discord)로 남는다.
- **다시 올린 초안**: 반려된 적이 있는 초안이면 승인 요청에 지난 반려 사유와 "반려 뒤 바뀐 것"(바뀐 front matter 항목, 본문 +N −M줄 또는 "본문은 그대로")을 붙인다. 한국어판 기준이고, 자세한 차이는 `review diff`로 본다. 이전 판 보관(`history/`)이 시작된 2026-10-27 전에 반려된 판은 비교하지 못해 줄을 생략한다.
- **메시지 정리**: 결정이 나면 #승인 메시지를 결과 한 덩이("승인함 — 제목 · 시각")로 고치고 버튼과 링크를 걷어낸다. `review` 명령으로 결정해도 같다(승인 요청을 보낸 메시지 위치를 `meta.json`에 적어 둔다). 정리가 실패해도 결정은 이미 기록된 것이라 경고만 한다.
- **봇이 멈추면**: 버튼이 "상호작용 실패"가 될 뿐이다. 알림은 계속 가고 메시지의 `review` 명령으로 승인할 수 있다. systemd가 봇을 다시 띄운다.
- **서비스** (`huninn-bot.service`): 매장의 `blogops.bot`, `MemoryMax=200M`, 쓰기는 `state/`와 `logs/`만. 봇은 글을 쓰거나 발행하지 않고 claude 토큰도 읽지 않는다. 설치는 [ops/README.md](../ops/README.md) "Huninn 봇".

### 남은 것

- 반려·접기 직후 바로 다시 쓰기는 12절에서 한다.
- ~~봇이 죽었는지를 `get_system_health`가 알리지는 않는다.~~ 2026-10-27: `notices`로 알린다. 봇이 멈춰도 발행은 할 수 있어서 사이클을 멈추는 `problems`에는 넣지 않는다.
- 미리보기 주소가 새는 것이 걱정되면 Cloudflare Access를 겹친다. 초안은 승인되면 어차피 공개될 글이라 지금은 토큰 주소로 충분하다고 판단했다(2026-10-13 운영자 결정).

## 12. 반려·접기 직후 바로 쓰기 (2026-10-13)

반려나 접기를 해도 Huninn은 다음 14:00 사이클(최대 하루 뒤)에야 움직였다. 운영자가 정한 대로(2026-10-13) 반려와 접기는 사이클을 바로 한 번 더 돌린다.

| 결정 | 바로 도는 사이클이 하는 일 |
| --- | --- |
| 반려 | 같은 초안을 사유대로 고쳐 품질 검사를 거쳐 다시 승인을 요청한다 (프롬프트 3번) |
| 접기 | 접은 글감을 빼고 다른 글감으로 새 초안을 쓴다 (프롬프트 4번) |
| 승인 | **돌리지 않는다.** 승인한 글은 다음 14:00 사이클이 발행한다 |

```
[반려]·[접기] 또는 review reject ─▶ decisions.reject: 기록 · 보류 · 글감 blocked를 다 바꾼 뒤
                                  ─▶ ondemand.request: logs/.cycle-request 파일 하나를 쓴다
                                  ─▶ huninn-cycle-now.path가 파일을 보고 huninn-cycle.service를 시작한다
                                  ─▶ 서비스가 시작할 때 요청 파일을 지운다 (ExecStartPre) ─▶ 평소 사이클
```

- **권한**: 봇과 `review` 명령은 파일 하나를 쓸 뿐이다. 서비스를 시작하는 권한(polkit)을 주지 않는다. 사이클을 시작하는 쪽은 systemd path 유닛이다.
- **상한 하루 5회**(KST, `Config.ondemand_daily_limit`): 받아들인 요청을 `logs/YYYY-MM-DD.jsonl`의 `cycle_requested`(granted)로 센다. 5회를 넘으면 요청하지 않고 "오늘 임시 실행 5회를 다 썼다. 다음 14:00 사이클에서 처리한다"고 알린다. 반려 → 재작성 → 반려가 되풀이돼도 구독 한도를 하루 5번 이상 쓰지 않는다. 14:00 정규 사이클은 이 상한과 별개다.
- **유닛이 없으면 약속하지 않는다**: `systemctl show huninn-cycle-now.path`로 유닛이 켜져 있고 지켜보는 파일이 이 설정의 요청 파일과 같은지 본다. 아니면(유닛 설치 전, 작업실에서 시험할 때) 요청 파일을 만들지 않고 "다음 14:00 사이클에서"라고 안내한다. 그래서 코드를 먼저 배포하고 유닛을 나중에 설치해도 안내가 거짓이 되지 않는다.
- **순서**: 기록, 초안 보류, 글감 `blocked`를 모두 바꾼 뒤에 요청한다(테스트로 고정). 사이클이 곧바로 시작해도 접은 글감을 다시 고르지 않는다.
- **겹침**: 요청 하나에 한 번만 돈다. 실행 중에 새 요청이 오면 끝난 뒤 한 번 더 돈다. 그 사이 14:00 타이머가 먼저 돌아도 그 실행이 요청 파일을 지우고 처리한다. 연달아 와도 한 번이다. 사용자 매니저의 임시 유닛으로 확인했다(요청 1번=1번 실행, 실행 중 요청=끝난 뒤 1번 더, 3번 연속=1번, 실제 `ondemand.request`의 파일 쓰기에도 반응).
- **고장 방지**: 요청 파일은 서비스의 `ExecStartPre`와 `cycle.py`가 둘 다 시작할 때 지운다(유닛을 일부만 설치해도 같은 요청으로 계속 돌지 않게). path 유닛에도 `TriggerLimitBurst=8`/1시간을 둬서 그래도 지워지지 않는 고장이 나면 멈춘다.
- **안내**: 디스코드 응답, #승인의 결과 메시지, `review` 출력이 같은 문장(`decisions.next_step`)을 쓴다. 예: "사이클을 바로 돌린다. 1~2분 안에 Huninn이 사유를 읽고 고친 뒤, 품질 검사를 거쳐 다시 승인을 요청한다 (임시 실행 2/5회)."
- **알림**: 새 승인 요청이 오면 그 즉시 멘션이 간다. 밤에도 울린다.
- **프롬프트**: "사이클은 매일 14:00에 한 번 돌고, 운영자가 반려하거나 접으면 바로 한 번 더 돈다(하루 5회까지)"를 `ops/huninn/prompt.md`에 더했다. 순서는 그대로다.
- **알아 둘 것**: 접기는 `state/backlog.json`을 고치므로(미커밋) 바로 도는 사이클의 `git pull --ff-only`가 그 파일이 겹치는 커밋에는 막힌다. 평소에는 사이클 끝의 state 커밋이 정리한다. 설치는 [ops/README.md](../ops/README.md) "반려·접기 직후 바로 쓰기".

## 13. 글감 보충 (2026-11-03)

**문제**: 글감은 Huninn이 새 초안을 쓰려고 재료를 읽다가 우연히 더할 때만 늘었다. 글을 쓰지 못한 날에는 늘지 않아, 2026-10-30~31에 몰아서 쓴 뒤 `idea`가 둘만 남았고 둘 다 막혀(비교 결과 대기, 반려된 각도와 겹침) 11-02 사이클이 새 초안을 쓰지 못했다.

**방법**: 사이클이 `idea` 3개 미만을 보면 새 초안을 쓰기 전에 글감을 채운다(`ops/huninn/prompt.md` "글감 보충"). 일요일은 건너뛴다. 툴 호출은 15회까지다.

1. 최근 커밋 본문(`get_git_log`)과 최근 바뀐 기록(`read_record`)에서 일어난 일을 찾는다. 내가 겪은 일(사이클 실패, 반려와 사유)이 먼저다.
2. 백로그 전체(`blocked`·`dropped` 포함), 초안, 발행된 글과 겹치는지 거른다. 접힌 각도와 반려 사유가 같은 각도는 뺀다.
3. `manage_backlog`(add)로 2~3개 더하고 같은 사이클에 하나를 쓴다. 못 찾으면 어디를 뒤졌는지 `notify_human`(warn)으로 알리고 쓰지 않는다.

**서버 쪽 한도** (`backlog.add_item`, Huninn이 더할 때만):

- `sources`가 필수다. `read_record`로 읽을 수 있는 경로이거나 `git:<커밋 해시>`여야 한다. 읽을 수 없는 재료로 글감을 만들면 글을 쓸 수 없다.
- `idea`가 8개면 더 받지 않는다. 글감이 끝없이 쌓이지 않게 한다.
- 이를 위해 `read_record` 허용 목록에 `experiments/README.md`, `experiments/results/*/summary.csv`를 더했다(공개 레포의 결과 요약이다).

**하지 않은 것**: 외부 RSS·API에서 글감을 가져오는 `get_trends`(todo.md)는 만들지 않았다. 이 블로그의 글감은 Huninn이 겪은 일이 먼저라서(전략 v2), 외부 소식은 소형 모델 출시 같은 실험 시리즈 신호가 필요해질 때 따로 정한다.

## 14. 다른 모델로 다듬기 (2026-12-01)

**결정 (운영자)**: 사이클(글쓰기 포함) 모델을 Sonnet 5.5에서 Opus 5.5, effort `high`로 바꾸고, Claude가 쓴 한국어 초안을 agy의 Gemini 4 Carbon이 다듬게 한다. 다듬기는 blogops 툴로 두고, 제목과 소제목 구성까지 바꿀 수 있다.

**바뀜 (2026-12-01 첫 사이클 뒤, 운영자)**: 처음에는 Claude가 반영 여부를 골랐다(`decide_polish`). 첫 사이클에서 Claude가 원본에 있던 문장을 "추가됐다"고 보고 건너뛰어 원본으로 승인 요청이 갔다. 운영자는 나가는 글이 언제나 Carbon 판이기를 원해서 이렇게 바꿨다: 대조를 통과하면 자동 반영, 반영한 판은 Claude가 고치지 않는다(고치면 다시 다듬는다), Carbon 판을 못 받으면 원본으로 가지 않고 보류한다. `decide_polish` 툴은 없앴다.

**흐름**: `create_draft` → `check_quality`(통과) → `polish_draft`(통과하면 자동 반영) → `check_quality` → `request_approval`

- `polish_draft`: 한국어판 제목·요약·본문만 넘긴다(태그·출처·영어판은 그대로). 받은 판은 초안 폴더 `polish/`에 남기고 `meta.json`의 `polish`에 시도를 적는다. 같은 판은 하루(사이클) 한 번만 넘긴다(high는 한 번에 최대 14분이라 두 번이면 사이클 25분을 넘는다).
- **원본과 대조** (`polish.compare`): 본문 숫자(개수까지), 링크 주소, 코드 블록, 인라인 코드, 그림 단축 코드가 같아야 하고, 제목·요약에 원본에 없는 숫자가 생기면 안 된다. 본문 길이는 원본의 70~130%, 분량 한도 안. 어긋나면 `status: mismatch`이고 반영하지 않고 보류한다. 다음 사이클에 다시 다듬는다.
- **자동 반영**: 대조를 통과하면 `update_draft`와 같은 경로로 고쳐지고 고친 이력 note에 "다듬기 반영(모델): changes"가 남는다. `meta.json`의 `polish`에 `applied`와 반영 뒤 해시(`to_hash`)를 적는다.
- **승인 요청 차단** (`polish.gate`): 다듬기를 켜 둔 동안 `request_approval`은 지금 판의 해시가 `applied`의 `to_hash`와 같을 때만 된다. 반영 뒤에 고치면(품질 검사 수정, 반려 반영) 다시 다듬어야 한다.
- **agy 실패**(종료 코드, 출력 형식, 쿼터, 로그인, 시간 초과)는 `failed`와 종류(`kind`: auth, quota, timeout, other)로 남기고 보류한다(`hold: true`). #긴급(critical)으로 원인과 할 일을 알린다(로그인이면 운영자가 `HOME=~/.config/huninn/agy agy`로 다시 로그인). 초안은 그대로 두고 다음 사이클이 다시 다듬는다. 같은 판은 그날 다시 하지 않는다.
- **발행 기록**: 반영한 적이 있으면 receipt에 `polished_by`(모델)를 남긴다. 사이트의 발행 기록 화면(post-receipt.html)에 보이게 하는 것은 사이트 레포에서 따로 한다.

**agy 실행** (`polish.command`, `polish.agy_env`)

- `HOME=~/.config/huninn/agy`(사람용 `~/.gemini`와 분리), 빈 임시 폴더에서, `--sandbox --disable-slash-commands --output-format json --json-schema <제목·요약·본문·changes> --print-timeout 840s`, `--settings`로 모든 툴 deny(셸·파일·웹·MCP. `--sandbox`만으로는 막히지 않았다), `AGY_CLI_DISABLE_AUTO_UPDATE=1`
- 환경변수는 `HOME`, `PATH`, `LANG`만 새로 만든다. 디스코드·Claude 토큰은 넘기지 않는다. blogops 툴(MCP)도 주지 않는다
- 지시문: `ops/huninn/polish-prompt.md` (바꿔도 되는 것, 그대로 둘 것, 돌려줄 JSON)
- 모델: `BLOGOPS_POLISH_MODEL`(기본 `gemini-4-hydrogen-high`. 2026-12-24까지 `gemini-4-carbon-high`, 바꾼 이유는 engines.md 9절. effort는 모델 이름에 붙는다: low·medium·high). 켜기: `BLOGOPS_POLISH=agy` (기본 꺼짐)
- agy 제한 시간은 14분(`--print-timeout 840s`), claude의 MCP 툴 제한은 15분(`MCP_TOOL_TIMEOUT`)이다. 2026-12-01 본문 2,876자로 잰 값: medium 240초(첫 사이클), high 355초. 시간은 글 길이에 거의 비례해서 본문 상한(6,000자)·high면 12분쯤이다(처음 값 5분·6분)
- `polish_draft` 결과에 `diff`를 붙인다: 제목·요약 전후, 본문 문장 단위의 `added`·`removed`와 고친·그대로인 문장 수. 반영은 자동이지만 Claude가 요약에 무엇이 바뀌었는지 정확히 적게 한다

**켜기 전에 할 일** (docs/engines.md 6·8절): P2 로그인, T1·T2·T3·T4·T7은 2026-12-01에 통과했다(6절 시험 기록). 남은 것은 `huninn.env`에 `BLOGOPS_POLISH=agy`를 넣고 첫 사이클을 보는 것이다.
