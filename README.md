# 박봉팔 (Bongpal)

학생회 Discord 대화에서 일정을 추출해 카드로 추적하고, 다가온 일정을 아침에 알리는 봇.

- 규칙: [AGENTS.md](./AGENTS.md) · 계획: [docs/PLAN.md](./docs/PLAN.md) · 진행: [docs/PROGRESS.md](./docs/PROGRESS.md)
- 배포: [docs/DEPLOY.md](./docs/DEPLOY.md) · 배포 후 확인: [docs/CHECKLIST.md](./docs/CHECKLIST.md)

## 하는 일

1. 지정 서버의 텍스트/공지 채널, 공개 스레드, 포럼 포스트를 수집한다. 출력 채널을 볼 수 있는 모든 사람이
   볼 수 있는 채널만 모으고, 제외 목록과 비공개 채널은 모으지 않는다.
2. AI(Codex CLI, ChatGPT 로그인)가 새 메시지에서 일정을 하루 두 번 **제안**한다. 앱이 검증해서 근거가 명확한
   신규 항목만 바로 등록하고, 나머지(불확실한 신규, 기존 항목의 모든 변경)는 관리자 검토(`/review`)로 보낸다.
3. 출력 채널에 일정 하나당 카드 하나와 날짜순 목록 하나를 둔다. 바뀌면 새로 올리지 않고 그 자리에서 고친다.
   학생회 구성원은 누구나 카드에서 상태, 담당자, 부서, 날짜를 고칠 수 있고, 모든 변경은 기록되며 되돌릴 수 있다.
4. 아침에 3일 전, 1일 전인 일정과 날짜가 지난 일정을 메시지 하나로 알린다. 멘션과 DM은 쓰지 않는다.

Discord 개발자 포털에서 봇의 **Message Content Intent**와 **Server Members Intent**를 켠다. 뒤의 것이 꺼져 있으면
오류를 로그에 남기고, 대화에 나온 사람만 한 명씩 조회해 계속 동작한다.

## 설정 (`.env`, 서버에만)

`.env.example`을 복사해 채운다. 값은 이름이라 숫자 ID를 찾을 필요가 없다.

| 변수 | 설명 |
| --- | --- |
| `DISCORD_BOT_TOKEN` | 봇 토큰 (필수) |
| `SERVER` | 길드 이름, 정확히 일치 (필수) |
| `MEMBER_ROLE` | 학생회 역할 이름. 전원이 학생회면 `everyone` (필수) |
| `ADMIN_ROLES` | 관리자 역할 이름들, 쉼표 구분 (필수) |
| `OUTPUT_CHANNEL` | 출력 채널 이름의 일부, 유일하게 맞아야 함 (필수) |
| `EXCLUDED_CHANNELS` | 제외할 채널/카테고리 이름의 일부. 최초 실행 때 한 번만 DB에 들어간다 |
| `TZ`, `MORNING_BRIEFING_TIME`, `EVENING_BRIEFING_TIME` | 분석 시각. 기본 `Asia/Seoul`, `07:30`(알림 포함), `21:30` |
| `INITIAL_BACKFILL_DAYS`, `MESSAGE_RETENTION_DAYS`, `RESCAN_DAYS` | 기본 14, 30, 7 |
| `AI_PROVIDER` | `mock`(분석 안 함, 기본) 또는 `codex` |
| `AI_TIMEOUT_SECONDS`, `AI_MAX_CALLS_PER_DAY` | 기본 300, 10 |
| `CODEX_MODEL` | 비우면 Codex 기본 모델 |

필수 변수가 없으면 변수 이름만 알리고 종료한다(값은 출력하지 않는다). 이름이 0개 또는 2개 이상 맞으면
그 이름을 로그에 남기고 수집하지 않는다.

## 실행

운영은 Docker Compose 한 컨테이너다. 배포는 GitHub Actions가 한다(`docs/DEPLOY.md`).

```bash
docker compose up -d --build      # 서버에서 직접 띄울 때(최초 설정, 점검)
docker compose ps                 # STATUS가 healthy여야 한다
docker compose logs -f bongpal
```

볼륨: `bongpal-data`(`/data`, DB)와 `codex-home`(`/home/bongpal-ai/.codex`, Codex 인증). 컨테이너를 다시
만들어도 둘 다 유지된다. `docker compose down -v`는 둘 다 지우므로 쓰지 않는다.

## Codex 로그인 (박봉팔 전용 계정)

Codex는 봇과 다른 OS 사용자(`bongpal-ai`)로 실행된다. 로그인도 그 사용자로 한다.

```bash
docker compose exec -u bongpal-ai -e HOME=/home/bongpal-ai bongpal codex login --device-auth
docker compose exec -u bongpal-ai -e HOME=/home/bongpal-ai bongpal codex login status
```

그다음 `.env`에 `AI_PROVIDER=codex`를 넣고 `docker compose up -d`. ChatGPT 내부 API나 쿠키를 쓰지 않고,
사용 한도에 걸려도 유료 API로 바꾸지 않는다. 인증 파일을 복사하거나 출력하지 않는다.

## 명령어 (모두 본인에게만 보임)

| 명령 | 누가 |
| --- | --- |
| `/list`, `/my` (열린 일정, 내 일정), `/sync` (지금 수집/분석) | 학생회 |
| 카드와 목록의 상태 메뉴, [수정], [변경 기록], [일정 추가] | 학생회 |
| `/review` (제안을 하나씩 승인/반려), `/log` (최근 변경, 지운 일정 되살리기) | 관리자 |
| `/status`, `/preview` (목록, 카드, 알림 미리보기) | 관리자 |
| `/channel exclude\|include\|list`, `/department list\|add\|remove\|channel` | 관리자 |

## 백업과 복구

- 배포할 때마다 `deploy.sh`가 DB를 온라인 백업한다(`~/bongpal/backups/bongpal_*.db`, 최근 10개).
- 수동 백업(봇을 멈추지 않음, cron 가능): `bash ~/bongpal/app/deploy/backup.sh`
  → `~/bongpal/backups/manual_*.db`(최근 14개).
- 복구: `bash ~/bongpal/app/deploy/restore.sh ~/bongpal/backups/<파일>`. 현재 DB를 먼저 백업하고, 봇을 멈추고,
  무결성 검사 후 교체하고(남은 `-wal`/`-shm` 삭제), 다시 켠다.
- 도구: `python -m bongpal.dbtool backup|restore|check` (표준 라이브러리만 사용).

## 문제 해결

| 증상 | 확인 |
| --- | --- |
| 컨테이너가 계속 재시작 | `docker compose logs --tail 100 bongpal`. "필수 환경변수 누락", "Discord 로그인 실패"면 `.env` |
| 로그에 "설정 해석 실패" | 그 이름이 0개/2개 이상 맞음. `.env`의 이름을 고친 뒤 `docker compose up -d` |
| 카드나 알림이 안 올라옴 | `/status`의 카드, 알림 단계 오류. 출력 채널에 봇 권한(View, Send, Read History)이 있는지 |
| `/status`에 `AI_AUTH` | Codex 로그인 만료. 위 로그인 절차 다시 |
| `/status`에 `AI_USAGE_LIMIT` | 사용 한도. 기다리면 다음 실행에서 이어서 분석한다(메시지는 건너뛰지 않음) |
| 로그에 "구성원 목록을 볼 수 없습니다" | 개발자 포털에서 Server Members Intent를 켜고 봇을 다시 시작 |
| `/status`에 `CONFIG` | 이름 해석 실패. 위 "설정 해석 실패"와 같다 |
| 비공개 채널 내용이 걱정됨 | `/channel list`의 자동 제외 목록. 의심되면 `/channel exclude`로 즉시 제외(본문 즉시 삭제) |
| 배포 후 되돌리고 싶음 | `docs/DEPLOY.md`의 "롤백과 비상 조치" |

## 개발

```bash
uv sync --all-groups
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

테스트는 가짜 Discord, Mock Provider, 가짜 codex 실행 파일, 가짜 docker만 쓴다. Docker 이미지 자체는
GitHub Actions의 `image` job이 빌드하고 `deploy/image-check.sh`로 점검한다.
