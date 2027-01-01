# 진행 상황

세션을 시작하면 이 파일부터 읽는다. 작업 커밋마다 갱신한다.

## 현재 상태

- 완료: T1~T12 전부, 배포 전 수정, 첫 배포(healthy), Codex 로그인, `AI_PROVIDER=codex` 전환, 실제 분석 한 번.
- 완료: 브리핑을 없애고 일정 카드, 목록, 아침 알림으로 바꿈(`items.py`, `people.py`, `cards.py`, `board.py`).
- 다음 단계: 사용자가 `docs/CHECKLIST.md`의 "카드와 목록"부터 Discord에서 확인하고, 개발자 포털에서 Server Members
  Intent를 켠다. 학사일정 안내(PLAN "나중에 할 일")는 아직 만들지 않는다.
- 배포: `DEPLOY_ENABLED=true`. 코드가 바뀐 main push는 자동 배포된다.
- CI: test(ruff, pytest), image(Docker 빌드 + `deploy/image-check.sh` + `deploy/deploy-check.sh`), deploy(건너뜀).

## 개발 환경 메모 (Windows 개발 PC)

- 이 PC는 Windows 애플리케이션 제어 정책이 venv의 `python.exe` 런처를 막아 `uv run`이 실패한다.
  `uv sync --all-groups --frozen`으로 설치한 뒤 아래처럼 같은 검증을 실행했다.
  ```bash
  .venv/Scripts/ruff.exe check . && .venv/Scripts/ruff.exe format --check .
  PYTHONPATH="src;.venv/Lib/site-packages" <uv가 설치한 python.exe> -m pytest
  ```
  CI(ubuntu)는 원래대로 `uv run`을 쓴다.
- Docker가 없다. 대신 GitHub Actions `image` job이 이미지를 빌드하고 `deploy/image-check.sh`로 점검한다.
  실제 서버의 Docker 동작은 확인하지 못했다 (CHECKLIST 참고).
- `tests/test_deploy_script.py`는 Git Bash로 `deploy/deploy.sh`를 가짜 docker와 함께 실행한다.

## 작업 기록

### 사전 수정 (a)(b)(c)

- (a) `guild.py`: 역할 기본 권한 + @everyone/역할 overwrite로 실효 권한을 계산한다. 출력 채널을
  학생회 역할 없이 볼 수 있을 가능성이 있으면 소스는 모든 멤버에게 보여야 하고, 아니면 학생회 역할을
  가진 모든 멤버가 볼 수 있어야 한다. 카테고리 overwrite 상속 처리를 뺐다. 회귀 테스트 포함.
- (b) `docs/PLAN.md`: 검토 대상을 `proposals` 테이블로 옮기는 확정 사항과 결정 기록. 구현은 T4, T5.
- (c) `bongpal.health` heartbeat + Docker HEALTHCHECK, `deploy.sh`가 healthy 후 45초 안정성 관찰,
  CI concurrency group, 서버 flock, 문서만 변경 판단을 서버의 마지막 성공 배포 기준으로 이동,
  `bongpal.dbtool`로 무결성 검사 후 복구하고 남은 WAL/SHM 삭제.
- 실행한 검증: ruff check, ruff format --check, pytest 44개 통과 (로컬), Actions 테스트 통과(배포 단계는 DEPLOY_ENABLED=false로 skipped 확인).
- 확인 못 함: 실제 Docker HEALTHCHECK, 실제 배포/롤백 (CHECKLIST에 등록).

### T3 메시지 수집

- `migrations/0002_collection.sql`: channel_exclusions, sources(채널/스레드별 체크포인트), messages, ai_usage.
- `collector.py`: ENV seed(1회), 수집 단위 동기화(제외/사라짐 → 즉시 본문 삭제), 공개 스레드/포럼 포스트,
  페이지 단위 트랜잭션 체크포인트, RESCAN_DAYS 재조회(끝까지 성공했을 때만 삭제 판단), 보관 기간,
  실시간 수정/삭제, 새 채널 안내 표시, 분석 대기열과 하루 AI 호출 횟수.
- `discord_api.py`: discord.py HTTP 클라이언트로 원시 JSON 조회. `bot.py`: DB 연결, seed, 실시간 이벤트.
- 실행한 검증: ruff check, ruff format --check, pytest 66개 통과 (로컬).
- 확인 못 함: 실제 Discord 스레드/포럼 응답 형식, 레이트 리밋, 실시간 이벤트 (CHECKLIST).

### T4 업무와 일정 관리

- `migrations/0003_tasks.sql`: tasks(version, manual_fields, dedupe_key), task_assignees, events, item_sources,
  change_log, proposals, proposal_sources, run_log.
- `tasks.py`: 상태 전이 표, 권한(담당자/관리자, AI는 직접 변경 불가), 필드별 변경 이력, version 증가,
  숨김 조회, 제안 저장(대상 버전 기록)과 승인/반려(조건부 UPDATE, 버전 다르면 STALE).
- `db.transaction`: BEGIN IMMEDIATE, 중첩 시 바깥 트랜잭션에 합류.
- 실행한 검증: ruff check, ruff format --check, pytest 89개 통과 (로컬).
- 확인 못 함: 없음 (DB 로직만 있어 로컬 테스트로 충분).

### T5 AI 제안 검증과 반영

- `ai/schema.py` + `prompts/analysis_schema.json`(엄격 스키마, 일치 여부 테스트), `ai/provider.py`
  (AIProvider, ProviderError 분류, MockProvider), `ai/apply.py`(전체 스키마 검증 → Action별 검증 →
  한 트랜잭션 반영, high 신규만 자동 등록, 나머지는 proposals, 중복 방지).
- 실행한 검증: ruff check, ruff format --check, pytest 120개 통과 (로컬).
- 확인 못 함: 없음 (Mock만으로 확인 가능한 범위).

### T6 컨텍스트 구성과 프롬프트

- `prompts/analyze_v1.md`: 데이터/지시 분리 규칙, 업무로 만들지 않는 것(잡담, 단순 제안 등)과 예시 7개,
  confidence 기준, 필드 규칙.
- `ai/context.py`: 대기 메시지를 오래된 순으로 글자 수 제한 안에서 묶음으로 나누고, 미완료 업무/가까운 일정/
  구성원(작성자, 멘션, 담당자)/현재 시각(TZ)을 붙인다. 묶음마다 검증용 BatchContext를 만든다.
- 실행한 검증: ruff check, ruff format --check, pytest 126개 통과 (로컬).
- 확인 못 함: 실제 Codex 모델이 이 프롬프트로 잡담/제안을 잘 걸러내는지 (배포 후 /review로 확인, CHECKLIST).

### T7 Codex CLI Provider

- `ai/codex.py`: 인자 배열 실행, 빈 임시 작업 폴더, 허용 목록 환경 변수, stdin 프롬프트, `-o` 결과 파일 +
  스키마 검증, 시간 초과 시 프로세스 그룹 종료, 오류 분류(AUTH/USAGE_LIMIT/TIMEOUT/INVALID_OUTPUT/
  UNAVAILABLE), 재시도는 TIMEOUT/INVALID_OUTPUT만 1회, asyncio.Lock으로 동시 실행 1개.
- `ai/provider.create_provider`, 설정 `CODEX_COMMAND`/`CODEX_HOME`/`CODEX_MODEL`.
- Dockerfile: `bongpal-ai` 사용자, sudo 규칙(codex만), bubblewrap, codex 0.180.0 바이너리(SHA256 고정),
  `/data` 0700. compose: `codex-home` 볼륨, `CODEX_COMMAND=sudo -n -H -u bongpal-ai ...`.
- 실행한 검증: ruff check, ruff format --check, pytest 139개 통과 (로컬, 가짜 codex 실행 파일).
  릴리스 tarball SHA256을 직접 내려받아 대조했다(x86_64).
- 확인 못 함: Docker 빌드, 컨테이너 안 sudo/bubblewrap 동작, 실제 로그인과 분석 (CHECKLIST).

### T8 명령어, 검토, 채널 관리

- `commands.py`: 권한(`actor_for`, `check_access`), /todo /mytodo /today /task create|edit|done, /review 목록과
  승인/반려, /status, /channel exclude|include|list. `render.py`: 멘션/마크다운 무력화, 원본 링크, 길이 제한.
- `discord_commands.py`: app_commands 등록(지정 서버에만 sync), ephemeral 응답, AllowedMentions.none,
  검토 버튼은 on_interaction에서 custom_id로 처리. `/sync`는 `client.sync_handler`(T10에서 연결)를 부른다.
- 실행한 검증: ruff check, ruff format --check, pytest 162개 통과 (로컬). 명령 트리 등록을 로컬에서 확인.
- 확인 못 함: 실제 Discord에서 명령 표시, 상호작용의 역할 정보, 버튼 동작 (CHECKLIST).

### T9 브리핑

- `briefing.py`: 아침/저녁 섹션, 원본 링크, 멘션 무력화, 2000자 분할 + 조각별 표식, 검토 대기는 건수만,
  새 채널 1회 안내, 분석 실패 안내(세부 내용 없음), 이미 게시된 조각 찾기(`find_posted`).
- 실행한 검증: ruff check, ruff format --check, pytest 169개 통과 (로컬).
- 확인 못 함: 실제 출력 채널에서 보이는 모양, 링크 이동 (CHECKLIST).

### T10 스케줄러와 실패 복구

- `migrations/0004_runs.sql`(runs, analysis_results), `pipeline.py`(단계별 run_log, 실패 단계부터 재시작,
  AI 응답 저장 후 반영, 게시 전 표식 확인, 하루 AI 호출 한도, asyncio 잠금, INTERRUPTED 정리, 실패 안내),
  `scheduler.py`(APScheduler cron, 10분 뒤 재시도 최대 3회, 시작 시 따라잡기 3시간 창).
- `bot.py`: DiscordPort(게시 시 AllowedMentions.none, 최근 봇 메시지 조회), SIGTERM 정상 종료, 백그라운드
  작업 정리. `main.py`: Provider/Pipeline/Scheduler 연결, `/sync` 연결.
- 실행한 검증: ruff check, ruff format --check, pytest 179개 통과 (로컬).
- 확인 못 함: 실제 시각에 APScheduler가 도는지, docker stop 시 정상 종료 로그 (CHECKLIST).

### T11 운영 준비

- CI `image` job + `deploy/image-check.sh`: 이미지 빌드, 사용자/sudo/파일/`/proc` 분리, 설정 누락 처리,
  헬스체크, dbtool, compose 볼륨 유지, `restore.sh` 복구를 실제 Docker에서 점검. Codex 샌드박스는 참고로만 출력.
- `deploy/backup.sh`(수동 온라인 백업), `deploy/restore.sh`(현재 DB 백업 → 정지 → stdin으로 복구 → 재기동),
  deploy.sh 롤백 복구도 stdin 방식으로 변경. compose에 `image:` 이름, `stop_grace_period`.
- README 완성, `docs/DEPLOY.md`를 배포 당일 순서 가이드로 전면 재작성(각 단계 "있으면 확인, 없으면 만들기").
- `workflow_dispatch` 추가(첫 배포용), codex `--web-search disabled`, 프롬프트에 도구 사용 금지 규칙.
- 실행한 검증: ruff check, ruff format --check, pytest 로컬 통과, Actions test/image job 통과(image-check 15개 PASS).
- 확인 못 함: 실제 서버에서의 빌드/배포/복구, 컨테이너 안 Codex 샌드박스 (CHECKLIST).

### T12 최종 점검

- `tests/test_integration.py`: 수집 → Mock 분석 → 반영 → 아침 게시 → `/review` 승인 → 완료 보고와 메시지 속
  지시 → 저녁 게시 → 재실행 시 중복 없음 → 다음 날. 비공개 채널 내용이 프롬프트/DB/브리핑에 없음을 확인.
- 보안 검토: 로그 호출 전체 확인(개수, 분류, 이름만), 봇 토큰 `SecretStr`, 게시와 응답은 AllowedMentions.none,
  Codex는 별도 사용자 + 최소 환경 + 웹 검색 끔. git 기록 검사(토큰, 키, 스노플레이크, IP 없음). 실제 이름일 수
  있는 값은 현재 파일에서 가상 이름으로 교체(과거 기록은 CHECKLIST에 사용자 판단으로 남김).
- CI `image` job에 `deploy/deploy-check.sh` 추가: 러너의 실제 Docker로 정상 배포, 크래시 루프 감지와
  DB 복구 롤백, 문서만 변경 건너뜀을 확인(모두 PASS).
- 실행한 검증: ruff check, ruff format --check, pytest 180개 통과 (로컬). Actions test, image 통과.
- 확인 못 함: 서버, 실제 Discord, 실제 Codex가 필요한 모든 항목 (`docs/CHECKLIST.md`).

### 배포 전 수정과 서버 준비 (2027-01-01)

- mock 분석 건너뛰기(SKIPPED, 메시지는 대기 유지), `deploy/bongpal-codex` 시간 제한 래퍼와 sudoers 축소, 운영과 같은
  codex 인자를 실제 바이너리로 점검, 모든 DB 쓰기를 `db.transaction`으로 통일. Intent가 꺼졌을 때 분명한 오류 로그.
- 실행한 검증: ruff check, ruff format --check, pytest 186개 통과(로컬, `uv run` 정상 동작). 로컬 Docker에서
  codex 인자(로그아웃 1, 인자 오류 2)와 시간 초과 뒤 남은 프로세스 0개 확인.
- 서버: `run-deploy.sh`를 가이드 내용으로 교체(이전 것은 `.bak`), `.env` 필수 값 입력(600, mock), 배포 키가 forced
  command로 등록된 것 확인, GitHub 시크릿 갱신(호스트 키는 검증된 known_hosts에서). 읽기 전용으로 이름 해석 확인.
- 확인 못 함: 실제 배포, Codex 로그인과 분석.

### 첫 배포와 실제 분석 (2027-01-01)

- 첫 배포 `BONGPAL_DEPLOY_RESULT=deployed`, healthy, 재시작 0회. Codex 기기 로그인, 컨테이너를 다시 만든 뒤에도 유지.
- 실제 분석 한 번(`/sync`와 같은 `Pipeline.run_sync()`, 게시 없음): 메시지 1762개, 묶음 6개, 수집 22초, 분석 약 5분,
  스키마 오류 0, 거부 0, 업무 41건, 일정 12건, 검토 대기 30건. 끝난 뒤 남은 codex 프로세스 없음.
- 찾은 문제: 밀린 메시지의 "내일" 같은 표현을 메시지가 아니라 분석한 날 기준으로 바꿔 날짜 7건이 틀렸다.
  이미 끝난 행사의 준비 업무도 등록됐다. `prompts/analyze_v2.md`로 고치고 메시지 시각에 요일을 붙였다.
- Codex 샌드박스(bubblewrap)는 서버에서도 안 뜬다. 그래도 분석은 성공했다. 보안 옵션은 풀지 않았다.
- 실행한 검증: ruff check, ruff format --check, pytest 187개 통과(로컬). Actions test, image 통과, 두 번째 배포 `deployed`,
  재배포 뒤 업무와 로그인 유지. 서버의 실제 모델에 가상 메시지를 한 번 보내 v2의 날짜 해석 확인(운영 DB 사용 안 함).
- 확인 못 함: 정기 브리핑 게시, Discord 명령과 버튼, v2로 한 실제 대화 분석, 서버에서의 롤백과 복구 (CHECKLIST).

### Discord 화면 개편 (2027-01-01)

- 브리핑: 메시지 하나(요약, embed 최대 세 개, 버튼), 꼬리말 표식, 예전 본문 표식 인식. 버튼: 내 업무, 전체 업무(쪽),
  완료 처리와 되돌리기, 업무 추가 입력 창, 업무 상세. `/todo` `/mytodo` `/today` `/review` `/status`도 같은 모양, `/preview` 추가.
- 수집, 백필, AI 프롬프트, 기존 업무와 일정은 바꾸지 않았다. DB 구조도 그대로라 migration이 없다.
- 함께 고친 것: 분석과 게시가 같은 초에 끝나면 방금 만든 업무가 "새 업무" 건수에서 빠지던 문제.
- 실행한 검증: ruff check, ruff format --check, pytest 217개 통과(로컬). Actions test, image 통과, 배포 `deployed`, 서버
  healthy. 서버에서 운영 DB를 읽기 전용으로 열어 아침/저녁 미리보기와 목록, 검토, 상세 화면을 만들었고 모두 Discord 길이
  제한 안이다. 채널에는 아무것도 올리지 않았고 업무, 일정, 메시지 수는 배포 전과 같다.
- 지켜볼 것: 지난 업무가 5건을 넘으면 "지금 챙길 일"이 지난 업무로만 차서 오늘 마감이 "외 N건"에 들어간다(요청한 순서대로다).
- 확인 못 함: 실제 Discord에서 보이는 모양과 버튼 동작(CHECKLIST, `/preview`로 확인).

### v2로 운영 데이터 재분석 (2027-01-01)

- 사용자 요청으로 메시지 1762개를 v2로 다시 분석해 기존 AI 업무 41, 일정 12, 제안 30건을 업무 14, 일정 2, 제안 27건으로
  바꿨다. 사람이 고친 항목은 없었다. DB 복사본에서 분석해 확인한 뒤 한 트랜잭션으로 반영했고, 직전에 백업했다.
  예전 번호는 다시 쓰지 않고 `change_log`의 예전 기록도 남겼다.
- 등록된 일정 2건과 마감일이 있는 업무 3건의 날짜를 원문과 대조했고 모두 맞다.
- 출력 채널의 예전 브리핑 5개를 지우고 새 모양의 아침 브리핑을 하나 올렸다(embed 2개, 버튼 4개를 API로 확인).
- 프롬프트 한도를 125,000자 안팎으로 키우면 Codex가 결과 파일 없이 끝났다(INVALID_OUTPUT, 재시도도 같음). 기본
  60,000자로는 6번 모두 성공했다. `DEFAULT_MAX_CHARS`를 키우지 않는다.
- AI 호출은 사용자 승인으로 이날만 한도 10회를 넘겨 13회 기록했다(설정은 그대로). 그래서 이날 저녁 실행은 새 메시지를
  분석하지 않고 다음 실행으로 넘긴다.
- 확인 못 함: 사람이 Discord에서 본 모양과 버튼 동작.

### 일정 카드로 개편 (2027-01-01)

- `migrations/0005_items.sql`: 업무와 일정을 items 하나로. `people.py`(이름 맞추기, 부서), `items.py`(변경, 동시 수정,
  되돌리기, 제안), `cards.py`(모양, 알림), `board.py`(채널과 맞추기), `panels.py`(수정 화면), 프롬프트 `analyze_v3`,
  `fill_v1`. `tasks.py`, `briefing.py`는 없앴다.
- 실행한 검증: ruff check, ruff format --check, pytest 278개 통과(로컬, 세 부분으로 나눠 실행). 운영 DB 복사본으로 서버
  컨테이너 안에서 migration, 구성원과 부서, 실제 Codex로 담당자 채우기, 카드와 목록 만들기를 미리 돌렸다(채널에는
  아무것도 안 올림). 무결성 이상 없고 목록은 Discord 제한 안이다. 복사본은 지웠다.
- 담당자 채우기는 5건을 물었고 채운 것은 0건이다. 원문을 직접 대조했고 담당자가 적힌 것은 없었다.
- Server Members Intent는 아직 꺼져 있다(API 플래그와 403으로 확인). 한 명씩 조회하는 방식으로 동작한다.
- 확인 못 함: 사람이 Discord에서 본 모양과 버튼 동작, 실제 아침 알림, Intent를 켠 상태의 전체 구성원 조회.
- 배포: Actions test, image 통과, `BONGPAL_DEPLOY_RESULT=deployed`, healthy, 재시작 0회. 운영 DB migration 뒤 무결성 이상 없음.
  예전 브리핑 1개를 지우고 목록 1개와 카드 15개를 날짜순으로 올렸다. 열린 일정마다 카드가 하나이고 목록 링크가 모두
  맞는 것, 중복과 남은 예전 메시지가 없는 것을 API로 확인했다.
- AI 호출은 사용자 승인으로 이날만 한도를 넘겼다(14회, 그날만 18회까지 허용).
