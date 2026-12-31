# 사용자 확인 체크리스트

서버, 실제 Discord, 실제 Codex 로그인이 있어야 확인할 수 있는 항목이다. 개발 PC에서는 가짜 데이터와
Mock으로만 확인했으므로, 배포 당일 `docs/DEPLOY.md` 순서대로 진행하면서 하나씩 체크한다.

## 배포와 운영

- [ ] Docker 이미지가 서버에서 빌드된다 (GitHub Actions 러너에서는 빌드와 `deploy/image-check.sh` 점검이
      통과했다. 서버에서는 아직 안 해 봤다).
- [ ] 컨테이너 HEALTHCHECK가 봇 연결 후 `healthy`가 된다 (`docker inspect` 확인).
- [ ] 첫 배포 결과가 Actions 요약에 "배포 완료"로 나오고 `~/bongpal/.last_good_sha`가 생긴다.
- [ ] 일부러 실패하는 커밋(예: 잘못된 토큰)을 배포하면 크래시 루프가 감지되고 이전 버전으로 되돌아간다.
      (가짜 docker로는 시나리오 테스트를 했지만 실제 Docker 동작은 확인하지 못했다.)
- [ ] 롤백 시 DB 복구가 `docker compose run`으로 실제 볼륨에 적용되고 `-wal`/`-shm`이 남지 않는다.
- [ ] 문서만 바꾼 push가 Actions 요약에 "배포 건너뜀 (문서만 변경)"으로 나온다.
- [ ] 두 push를 연달아 하면 두 번째 deploy job이 첫 번째가 끝날 때까지 기다린다.
- [ ] 서버의 `run-deploy.sh`가 `flock`을 잡는다 (`flock`이 설치돼 있는지 포함).
- [ ] `bash deploy/backup.sh`가 `~/bongpal/backups/manual_*.db`를 만들고, `deploy/restore.sh`로 그 파일을
      복구할 수 있다 (서버 계정 UID가 1000이 아니어도).
- [ ] 컨테이너를 `docker compose up -d --force-recreate`로 다시 만들어도 업무와 Codex 로그인이 유지된다.

## Discord 연결과 수집

- [ ] 실제 서버에서 `SERVER`, `MEMBER_ROLE`, `ADMIN_ROLES`, `OUTPUT_CHANNEL` 이름이 유일하게 해석된다
      (봇 로그의 "설정 해석 완료" 줄).
- [ ] 최초 실행 때 `EXCLUDED_CHANNELS`가 DB에 seed되고, 로그의 제외 개수가 기대와 맞다.
- [ ] 비공개 채널(학생회 역할 overwrite 없이 @everyone만 막힌 채널)이 수집 대상에 없다.
- [ ] 공개 스레드, 보관된 스레드, 포럼 포스트 메시지가 수집된다. 비공개 스레드는 수집되지 않는다.
- [ ] 메시지를 수정/삭제하면 DB에 바로 반영된다 (실시간 이벤트).
- [ ] 초기 백필이 레이트 리밋에 걸려도 오류 없이 끝난다 (discord.py가 대기 처리).

## 명령어와 검토

- [ ] 지정 서버에서만 슬래시 명령 8개(`/todo`, `/mytodo`, `/today`, `/task`, `/sync`, `/review`, `/status`,
      `/channel`)가 보이고, 응답은 본인에게만 보인다.
- [ ] 학생회 역할이 없는 계정은 모든 명령이 거부되고, 관리자 역할이 없는 학생회원은 `/review`, `/status`,
      `/channel`이 거부된다 (Members intent 없이 상호작용의 역할 정보로 판단되는지).
- [ ] `/review` 버튼을 두 번 눌러도 한 번만 반영되고, 봇을 재시작한 뒤에도 예전 `/review` 메시지의 버튼이 동작한다.
- [ ] `/channel exclude`로 채널을 빼면 즉시 `/status`에 반영되고 그 채널 업무가 `/todo`에서 사라진다.

## 브리핑

- [ ] 아침 07:30, 저녁 21:30(TZ 기준)에 출력 채널에 브리핑이 올라오고, 업무의 [원본] 링크가 해당 메시지로 간다.
- [ ] 브리핑 안의 이름/제목 때문에 알림(멘션)이 가지 않는다.

## 스케줄러와 복구

- [ ] 배포(재시작) 중이던 정기 실행이 재시작 뒤 이어서 끝나고 브리핑이 한 번만 올라온다.
- [ ] `docker compose stop` 시 로그에 "SIGTERM 받음, 정상 종료합니다"와 "박봉팔 종료"가 남는다.
- [ ] `/status`에 단계별 실행 기록과 이번에 제외된 채널(사유)이 보인다.

## Codex

- [ ] 이미지 빌드 중 codex 바이너리 SHA256 검사가 통과한다 (서버 아키텍처가 amd64 또는 arm64인지 포함).
- [ ] `docker compose exec -u bongpal-ai -e HOME=/home/bongpal-ai bongpal codex login --device-auth`로
      박봉팔 전용 계정에 로그인된다 (DEPLOY.md 참고).
- [ ] 봇 사용자로 `sudo -n -H -u bongpal-ai /usr/local/bin/codex --version`이 비밀번호 없이 실행된다.
- [ ] 봇 사용자는 `/home/bongpal-ai/.codex/auth.json`을, `bongpal-ai`는 `/data`와 봇의
      `/proc/<pid>/environ`을 읽을 수 없다.
- [ ] `AI_PROVIDER=codex`로 `/sync` 한 번이 성공한다.
- [ ] 서버 컨테이너에서 `docker compose exec bongpal sudo -n -H -u bongpal-ai /usr/local/bin/codex sandbox -- /bin/true`
      결과를 확인한다. CI 러너에서는 시작되지 않았다. 안 되더라도 분석은 될 수 있지만(명령을 실행하지 않으므로),
      샌드박스를 살리려고 컨테이너 보안 옵션을 풀지는 말고 결과를 보고 다시 정한다.
- [ ] 로그아웃 상태, 사용 한도 상태에서 `/status`에 각각 AUTH, USAGE_LIMIT로 보인다 (stderr 패턴 분류가
      실제 문구와 맞는지).

## AI 분석 품질

- [ ] 첫 분석 뒤 `/review`와 브리핑을 보고 잡담/단순 제안이 업무로 등록되지 않았는지 확인한다. 문제가
      있으면 `prompts/analyze_v2.md`를 만들어 기준과 예시를 고친다.
