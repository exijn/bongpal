# 배포

`main`에 push되면 GitHub Actions(`ci.yml`)가 테스트를 돌리고, 통과하면 `deploy` job이 SSH로
서버에 접속해 고정된 배포 스크립트 하나만 실행한다. 에이전트나 사람이 서버에 직접 접속해서
배포하지 않는다 — 서버 직접 접속은 최초 설정과 상태 확인에만 쓴다.

## 전체 구조

```
GitHub Actions (deploy job)
  └─ ssh deploy@서버 "deploy"   # 어떤 문자열을 보내도 서버가 무시한다
       └─ sshd가 authorized_keys의 forced command로 강제 실행:
            ~/bongpal/run-deploy.sh         (저장소 밖, 수정 불가 고정 스크립트)
              0. flock으로 배포 잠금 (겹치는 배포 방지)
              1. git fetch && git reset --hard origin/main   (레포를 최신으로)
              2. exec bash deploy/deploy.sh                  (새 프로세스로 교체 실행)
                   - 마지막 성공 배포 이후 문서만 바뀌었으면 재시작 없이 종료
                   - DB 온라인 백업 (bongpal.dbtool, 무결성 검사)
                   - docker compose build && docker compose up -d
                   - HEALTHCHECK healthy 대기 후 45초 동안 재시작 없는지 관찰
                   - 실패 시 이전 커밋으로 되돌리고, 봇을 멈춘 뒤 백업 DB 복구
                     (남은 -wal/-shm 삭제) 후 재기동
                   - 마지막 줄: BONGPAL_DEPLOY_RESULT=deployed|skipped-docs-only|rolled-back|failed
```

`run-deploy.sh`를 저장소 밖에 두고 수정 불가능한 고정 스크립트로 유지하는 이유: 만약 이 스크립트가
저장소 안에 있었다면, 실행 도중 `git reset --hard`가 자기 자신의 파일을 바꿔버려서 셸이 스크립트를
읽다가 깨질 수 있다. `exec`로 새 프로세스를 띄워 `deploy/deploy.sh`(저장소 안, 매 배포마다 최신)를
읽게 하면 이 문제가 없다.

## 서버 최초 설정 (최초 1회, 사람이 하거나 에이전트가 초기 설정 단계에서 수행)

1. 박봉팔 전용 디렉터리 생성: `~/bongpal/{app,data,backups}`. 기존 서비스/컨테이너/방화벽/SSH 서버
   설정은 건드리지 않는다.
2. `~/bongpal/app`에 저장소를 clone한다.
3. 배포 전용 SSH 키(ed25519)를 **이 작업을 수행하는 PC**에서 새로 생성한다. 저장소 밖에 보관하고,
   개인 키를 저장소나 GitHub에 올리지 않는다.
4. 서버의 `~/.ssh/authorized_keys`를 백업한 뒤, 배포 키의 공개키를 forced command로 제한해서 한 줄만
   추가한다.

   ```
   command="/home/<user>/bongpal/run-deploy.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty,no-user-rc ssh-ed25519 AAAA... bongpal-deploy
   ```

   이 키로 접속하면 클라이언트가 어떤 커맨드를 보내든 서버는 `run-deploy.sh`만 실행한다.
5. `~/bongpal/run-deploy.sh` 생성 (저장소 밖, 실행 권한 700):

   ```bash
   #!/usr/bin/env bash
   set -euo pipefail
   exec 9>"$HOME/bongpal/.deploy.lock"
   flock -w 900 9 || { echo "다른 배포가 진행 중"; echo "BONGPAL_DEPLOY_RESULT=failed"; exit 1; }
   export BONGPAL_LOCK_HELD=1
   REPO_DIR="$HOME/bongpal/app"
   cd "$REPO_DIR"
   git fetch origin main
   git reset --hard origin/main
   export BONGPAL_REPO_DIR="$REPO_DIR"
   export BONGPAL_BACKUP_DIR="$HOME/bongpal/backups"
   export BONGPAL_LAST_GOOD_FILE="$HOME/bongpal/.last_good_sha"
   exec bash "$REPO_DIR/deploy/deploy.sh"
   ```

6. `~/bongpal/app/.env` 생성: `.env.example`을 복사하고 값은 비워 둔 채 권한을 `chmod 600`으로
   설정한다. 값은 서버 관리자가 직접 채운다 — 에이전트는 이 파일을 읽거나 출력하지 않는다.
7. 이 PC의 `known_hosts`에 있는 서버 호스트 키를 그대로 `DEPLOY_KNOWN_HOSTS` 시크릿 값으로 쓴다
   (새로 스캔하지 않음 — 이미 신뢰하는 값을 재사용).
8. GitHub repo secrets: `DEPLOY_HOST`, `DEPLOY_PORT`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`,
   `DEPLOY_KNOWN_HOSTS`. GitHub repo variables: `DEPLOY_ENABLED`(기본 미설정 = 배포 건너뜀),
   `DEPLOY_PATH`(`~/bongpal/app`, 기록용).
9. `.env`를 채우기 전까지 `DEPLOY_ENABLED`는 설정하지 않는다. 값을 다 채웠다는 확인을 받은 뒤
   `DEPLOY_ENABLED=true`로 설정하고 첫 배포 결과를 확인한다.

## 복구

- `deploy/deploy.sh`는 빌드/기동/헬스체크가 실패하면 자동으로 이전 커밋 + 가장 최근 DB 백업으로
  되돌리려 시도한다.
- 자동 복구마저 실패하면 서버에 **상태 확인 목적으로만** 직접 접속해 `docker compose logs`,
  `~/bongpal/backups/`의 백업 목록을 확인한다. 배포는 여전히 GitHub Actions로만 한다.
- 백업은 최근 10개만 보관한다.

## 문서만 바뀐 push

deploy job은 한 번에 하나만 실행된다(`concurrency: deploy-production`). 대기 중인 배포가 새 push로
대체될 수 있으므로, 문서만 바뀌었는지는 서버의 `deploy.sh`가 마지막으로 성공 배포된 커밋
(`~/bongpal/.last_good_sha`)과 비교해 판단한다. `docs/` 또는 루트 `*.md`만 바뀌었으면 컨테이너를 다시
만들지 않고, Actions 요약에 "배포 건너뜀"으로 남는다.
