# 사용자 확인 체크리스트

서버, 실제 Discord, 실제 Codex 로그인이 있어야 확인할 수 있는 항목이다. 개발 PC에서는 가짜 데이터와
Mock으로만 확인했고, Docker 관련은 GitHub Actions 러너에서 확인했다(각 항목에 적음). 배포 당일
`docs/DEPLOY.md` 순서대로 진행하면서 하나씩 체크한다.

## 배포 전에 결정할 것

- [ ] **과거 커밋 기록의 이름**: T1/T2 커밋(`060b057`, `2bcbdf2`)의 `tests/test_guild.py`, `tests/test_config.py`,
      `docs/PLAN.md`에 실제 채널/역할 이름일 수도 있는 한국어 이름이 있었다. 현재 파일에서는 가상 이름으로
      바꿨지만 공개 저장소의 기록에는 남아 있다(`git show 2bcbdf2 -- tests/test_guild.py`로 확인). 실제 이름이 맞다면 기록을 지우려면 force push가 필요하므로
      (AGENTS.md에서 금지) 사용자가 직접 판단한다. 토큰, 키, Discord ID, IP는 기록에서 발견되지 않았다.
- [ ] 커밋 작성자 이메일이 공개 기록에 있다(이 PC의 git 설정). 원하면 GitHub noreply 주소로 바꾼다.

## 배포와 운영

- [x] 서버에서 Docker 이미지가 빌드된다. (Actions 러너: 빌드 통과)
      → 2027-01-01 서버 확인.
- [x] 첫 배포 결과가 Actions 요약에 "배포 완료"로 나오고 `~/bongpal/.last_good_sha`가 생긴다.
      → 2027-01-01 서버 확인(`BONGPAL_DEPLOY_RESULT=deployed`).
- [x] 컨테이너 HEALTHCHECK가 봇의 실제 Discord 연결 후 `healthy`가 된다. (러너: heartbeat가 있으면 healthy,
      없으면 unhealthy임을 확인. 실제 연결로는 미확인)
      → 2027-01-01 서버 확인.
- [ ] 서버에서도 크래시 루프가 감지되고 이전 버전 + DB 백업으로 되돌아간다. (러너의 실제 Docker로 가짜 봇을
      써서 `deploy/deploy-check.sh` 통과: 정상 배포, 크래시 루프 롤백과 DB 복구, 문서만 변경 건너뜀)
- [ ] 두 push를 연달아 하면 두 번째 deploy job이 첫 번째가 끝날 때까지 기다린다(concurrency).
- [x] 서버의 `run-deploy.sh`가 `flock`을 잡는다 (`flock` 설치 여부 포함).
      → 2027-01-01 서버 확인(설치됨, 스크립트가 사용함, 그 스크립트로 배포 성공).
- [ ] 서버에서 `bash deploy/backup.sh`와 `deploy/restore.sh`가 동작한다(서버 계정 UID가 1000이 아니어도).
      (러너: `restore.sh`로 실제 볼륨 DB 교체 확인)
      → 백업은 서버에서 확인. 복구는 운영 DB를 바꾸므로 실행하지 않았다.
- [x] `docker compose up -d --force-recreate` 뒤에도 업무와 Codex 로그인이 유지된다. (러너: 볼륨 유지 확인)
      → 2027-01-01 서버 확인(다시 만든 뒤 로그인 유지, 재배포 뒤 업무와 로그인 유지).
- [ ] 백업 파일(`~/bongpal/backups`)에는 백업 시점의 메시지 본문이 들어 있다. 나중에 삭제/제외된 메시지 본문이
      최대 보관 개수(배포 10개, 수동 14개)만큼 남을 수 있다. 민감한 채널을 제외했으면 오래된 백업을 지운다.

## Discord 연결과 수집

- [x] `SERVER`, `MEMBER_ROLE`, `ADMIN_ROLES`, `OUTPUT_CHANNEL` 이름이 유일하게 해석된다(로그 "설정 해석 완료").
      → 2027-01-01 서버 확인.
- [ ] 최초 실행 때 `EXCLUDED_CHANNELS`가 DB에 들어가고(`/channel list`), 제외 개수가 기대와 맞다.
      → DB에 들어간 것과 제외 개수는 확인. `/channel list` 화면은 미확인.
- [ ] 비공개 채널(학생회 역할 overwrite 없이 @everyone만 막힌 채널 포함)이 `/channel list`의 자동 제외에 있고
      수집 대상에 없다.
- [ ] 공개 스레드, 보관된 스레드, 포럼 포스트 메시지가 수집되고 비공개 스레드는 수집되지 않는다.
- [ ] 메시지를 수정/삭제하면 DB에 바로 반영된다(실시간 이벤트).
- [x] 초기 백필이 레이트 리밋에 걸려도 오류 없이 끝난다(discord.py가 대기 처리).
      → 2027-01-01 서버 확인(메시지 1762개, 오류 0).

## 명령어와 검토

- [ ] 지정 서버에서만 슬래시 명령 9개(`/preview`, `/todo`, `/mytodo`, `/today`, `/task`, `/sync`, `/review`, `/status`,
      `/channel`)가 보이고, 응답은 본인에게만 보인다.
- [ ] 학생회 역할이 없는 계정은 모든 명령이 거부되고, 관리자가 아닌 학생회원은 `/review`, `/status`,
      `/channel`이 거부된다(Members intent 없이 상호작용의 역할 정보로 판단되는지).
- [ ] `/review`가 제안을 하나씩 현재 값 → 제안 값으로 보여 주고 [다음]이 동작한다.
- [ ] `/review` 버튼을 두 번 눌러도 한 번만 반영되고, 봇 재시작 뒤에도 예전 `/review` 메시지의 버튼이 동작한다.
- [ ] `/channel exclude`로 채널을 빼면 즉시 `/status`에 반영되고 그 채널 업무가 `/todo`에서 사라진다.

## 브리핑

- [ ] 아침 07:30, 저녁 21:30(TZ 기준)에 브리핑이 메시지 하나로 올라오고, 제목 링크가 원본 메시지로 간다.
      → 2027-01-01 아침 실행은 예전 모양(메시지 5개)으로 게시 기록 확인. 새 모양은 미확인.
- [ ] `/preview`로 아침과 저녁 모양을 PC와 휴대폰에서 본다(색, 줄바꿈, 제목 링크). 채널에는 아무것도 안 올라간다.
- [ ] 브리핑의 [내 업무] [전체 업무] [완료 처리] [업무 추가]가 누른 사람에게만 답하고 브리핑은 그대로다.
- [ ] 완료 처리 뒤 [되돌리기]가 되고, 재배포 전에 올라온 브리핑의 버튼도 재배포 뒤에 동작한다.
- [ ] 업무 상세의 [진행 중] [완료] [막힘] [수정]이 담당자와 관리자에게만 보인다. 이전/다음으로 쪽이 넘어간다.
- [ ] 브리핑 안의 이름/제목 때문에 알림(멘션)이 가지 않는다.

## 스케줄러와 복구

- [ ] 배포(재시작) 중이던 정기 실행이 재시작 뒤 이어서 끝나고 브리핑이 한 번만 올라온다.
- [x] `docker compose stop` 시 로그에 "SIGTERM 받음, 정상 종료합니다"와 "박봉팔 종료"가 남는다.
      → 2027-01-01 서버 확인.
- [ ] `/status`에 단계별 실행 기록과 이번에 제외된 채널(사유)이 보인다.

## Codex

- [x] 이미지 빌드 중 codex 바이너리 SHA256 검사가 서버 아키텍처(amd64/arm64)에서 통과한다. (러너: amd64 통과)
      → 2027-01-01 서버 확인(amd64).
- [x] `docker compose exec -u bongpal-ai -e HOME=/home/bongpal-ai bongpal codex login --device-auth`로
      박봉팔 전용 계정에 로그인된다.
      → 2027-01-01 서버 확인.
- [x] 봇 사용자로 `sudo -n -H -u bongpal-ai /usr/local/bin/bongpal-codex 20 exec --help`가 실행된다.
      → 2027-01-01 서버 확인.
- [x] 봇 사용자는 Codex 인증 폴더를, `bongpal-ai`는 `/data`와 봇의 `/proc/<pid>/environ`을 읽을 수 없다.
      (러너: 통과. 서버에서도 같은 이미지라 같아야 한다)
      → 2027-01-01 서버 확인.
- [ ] `AI_PROVIDER=codex`로 `/sync` 한 번이 성공한다.
      → 같은 코드(`Pipeline.run_sync()`)를 서버에서 직접 돌려 성공했다. Discord의 `/sync` 명령은 미확인.
- [x] 서버에서 `docker compose exec -u bongpal-ai -e HOME=/home/bongpal-ai bongpal codex sandbox -- /bin/true`
      결과를 본다. 러너에서는 "bwrap: No permissions to create a new namespace"로 실패했다(비특권 user
      namespace 차단). 분석은 명령 실행이 필요 없어 그래도 될 수 있다. 샌드박스를 살리려고 컨테이너 보안 옵션을
      풀지 말고, 결과를 보고 다시 정한다.
      → 서버에서도 같은 오류로 안 뜬다. 그래도 분석은 성공했다. 보안 옵션은 그대로 둔다.
- [ ] 로그아웃 상태와 사용 한도 상태에서 `/status`에 각각 `AI_AUTH`, `AI_USAGE_LIMIT`로 보인다(stderr 패턴
      분류가 실제 문구와 맞는지. 공식 문서에 문구가 없어 추정한 패턴이다).

## AI 분석 품질

- [ ] 첫 분석 뒤 `/review`와 브리핑을 보고 잡담/단순 제안이 업무로 등록되지 않았는지 확인한다. 문제가 있으면
      `prompts/analyze_v2.md`를 만들어 기준과 예시를 고친다.
      → 첫 분석에서 상대 날짜 오류 7건과 이미 지난 행사의 준비 업무를 찾아 `analyze_v2`로 고쳤다. 가상 메시지로는 실제 모델이 날짜를 맞게 풀었다. 다음 실제 분석 결과를
        보고 다시 판단한다.
