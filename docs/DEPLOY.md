# 배포 가이드 (한 번에 배포하기)

배포 당일에 위에서부터 순서대로 진행한다. 서버 상태를 모르는 상태에서 시작하므로 **모든 단계는 먼저 이미
있는 것을 확인하고, 없을 때만 만든다.** 이미 있는 서비스, 컨테이너, 방화벽, SSH 서버 설정은 건드리지 않는다.

표기: `PC$`는 작업하는 PC(Git Bash 등), `서버$`는 서버 셸이다. `<...>`는 직접 채운다. 이 문서와 저장소에는
실제 주소, 계정, ID, 토큰을 적지 않는다(공개 저장소).

## 전체 구조

```
main에 push (또는 gh workflow run ci.yml --ref main)
└─ GitHub Actions
   ├─ test   : ruff, pytest (Mock Provider)
   ├─ image  : Docker 이미지 빌드 + 운영 성질 점검 (deploy/image-check.sh)
   └─ deploy : DEPLOY_ENABLED=true일 때만. 한 번에 하나(concurrency: deploy-production)
        └─ ssh 배포키로 접속 → 서버 authorized_keys의 forced command가 무조건 실행:
             ~/bongpal/run-deploy.sh (저장소 밖 고정 스크립트)
               0. flock으로 배포 잠금
               1. git fetch && git reset --hard origin/main
               2. exec bash deploy/deploy.sh
                    - 마지막 성공 배포 이후 문서만 바뀌었으면 재시작 없이 종료
                    - DB 온라인 백업(무결성 검사) → ~/bongpal/backups
                    - docker compose build && up -d
                    - HEALTHCHECK healthy 후 45초 동안 재시작 없는지 관찰 (크래시 루프 감지)
                    - 실패 시: 이전 커밋으로 되돌림 → 봇 정지 → 백업 DB 복구(남은 -wal/-shm 삭제) → 재기동
                    - 마지막 줄: BONGPAL_DEPLOY_RESULT=deployed|skipped-docs-only|rolled-back|failed
```

서버에 남는 것: `~/bongpal/app`(저장소), `~/bongpal/app/.env`, `~/bongpal/run-deploy.sh`,
`~/bongpal/backups/`, `~/bongpal/.last_good_sha`, `~/bongpal/.deploy.lock`, Docker 볼륨 `bongpal_bongpal-data`
(DB), `bongpal_codex-home`(Codex 인증). 배포는 `.env`, DB, 인증 볼륨을 덮어쓰거나 지우지 않는다.

---

## 0. 시작 전 확인 (PC)

```bash
PC$ gh auth status                       # GitHub 로그인
PC$ gh variable get DEPLOY_ENABLED       # false 여야 한다. 마지막 단계 전까지 false 유지
PC$ gh run list --limit 3                # main 최신 커밋의 test, image job이 success인지
```

준비물: 서버 주소/포트/계정(사용자가 알고 있는 값), Discord 봇 토큰, 박봉팔 전용 ChatGPT 계정.

## 1. 새 PC에서 서버 SSH 접속

1. 개인 접속 키가 있는지 확인하고, 없으면 만든다(배포 키와 별개).
   ```bash
   PC$ ls ~/.ssh/
   PC$ ssh-keygen -t ed25519 -C "<이 PC 이름>"          # id_ed25519가 없을 때만
   ```
2. 서버에 공개키 등록. 다른 접속 수단(비밀번호, 기존 PC)이 있어야 한다.
   ```bash
   PC$ ssh-copy-id -p <포트> <계정>@<주소>              # 또는 기존 PC에서 authorized_keys에 한 줄 추가
   ```
3. 처음 접속할 때 표시되는 호스트 키 지문을 서버 관리 화면이나 기존 PC의 `known_hosts`와 대조한다.
   ```bash
   PC$ ssh -p <포트> <계정>@<주소> 'echo 접속 확인'
   서버$ for f in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$f"; done   # 서버 쪽 지문
   ```

## 2. 서버 상태 확인 (읽기만)

```bash
서버$ uname -m; cat /etc/os-release | head -3        # x86_64(amd64) 또는 aarch64(arm64)여야 한다
서버$ docker --version; docker compose version       # 없으면 3단계
서버$ command -v git flock                           # flock은 util-linux
서버$ ls -la ~/bongpal 2>/dev/null                   # 이전 설정이 남아 있는지
서버$ docker ps --format '{{.Names}}\t{{.Status}}'   # 다른 서비스 확인(건드리지 않는다)
서버$ docker volume ls | grep bongpal                # 이전 DB/인증 볼륨이 있는지
서버$ grep -c bongpal-deploy ~/.ssh/authorized_keys  # 배포 키가 이미 있는지
서버$ df -h ~                                         # 여유 공간(이미지 빌드에 2GB 이상)
```

`~/bongpal`이 이미 있으면 아래 단계에서 "있으면" 쪽을 따른다. 볼륨이 있으면 지우지 않는다(이전 데이터).

## 3. 서버 준비

1. Docker가 없을 때만 공식 문서(docs.docker.com/engine/install)대로 Docker Engine과 compose 플러그인을
   설치하고, 배포 계정을 `docker` 그룹에 넣는다. `flock`, `git`이 없으면 패키지로 설치한다.
2. 디렉터리와 저장소:
   ```bash
   서버$ mkdir -p ~/bongpal/backups && chmod 700 ~/bongpal ~/bongpal/backups
   서버$ test -d ~/bongpal/app/.git || git clone https://github.com/exijn/bongpal.git ~/bongpal/app
   서버$ git -C ~/bongpal/app remote -v && git -C ~/bongpal/app status --short   # 있으면: 원격과 변경 확인
   ```
   이미 있던 `~/bongpal/app`에 커밋 안 된 변경이 있으면 지우지 말고 내용부터 확인한다.
3. `~/bongpal/run-deploy.sh` (저장소 밖 고정 스크립트). 이미 있으면 아래 내용과 같은지 비교하고, 다르면
   백업(`cp run-deploy.sh run-deploy.sh.bak`)한 뒤 바꾼다.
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
   ```bash
   서버$ chmod 700 ~/bongpal/run-deploy.sh
   ```

## 4. `.env` (서버에만)

```bash
서버$ test -f ~/bongpal/app/.env && cut -d= -f1 ~/bongpal/app/.env     # 있으면 변수 이름만 확인(값 출력 금지)
서버$ test -f ~/bongpal/app/.env || cp ~/bongpal/app/.env.example ~/bongpal/app/.env
서버$ chmod 600 ~/bongpal/app/.env && nano ~/bongpal/app/.env
```

- 필수: `DISCORD_BOT_TOKEN`, `SERVER`(길드 이름), `MEMBER_ROLE`(학생회 역할 이름, 전원이면 `everyone`),
  `ADMIN_ROLES`(쉼표), `OUTPUT_CHANNEL`(출력 채널 이름의 일부).
- `EXCLUDED_CHANNELS`는 **최초 실행 때 한 번만** DB에 들어간다. 이후 변경은 `/channel exclude|include`로 한다.
- 처음에는 `AI_PROVIDER=mock`으로 둔다(9단계에서 codex로 바꾼다). mock에서는 분석을 건너뛰고 메시지를 대기
  상태로 남기므로, codex로 바꾸면 그동안 모인 메시지부터 분석한다.
- `.env` 내용을 채팅, 이슈, 커밋에 붙여 넣지 않는다.
- Discord 개발자 포털 → 봇 앱 → Bot → Privileged Gateway Intents에서 **Message Content Intent를 켠다**.
  꺼져 있으면 봇이 연결하자마자 종료돼 배포가 실패한다. Server Members/Presence는 끈다. 봇 권한은 View Channels,
  Send Messages, Embed Links, Read Message History. 봇은 지정 서버 외의 서버를 무시한다.

## 5. 배포 전용 SSH 키

이미 `grep -c bongpal-deploy ~/.ssh/authorized_keys`가 1이고 GitHub 시크릿 `DEPLOY_SSH_KEY`가 그 키라는 것을
알고 있으면 건너뛴다. 모르거나 개인키가 없으면 새로 만든다(기존 줄은 새 줄을 넣은 뒤 지운다).

```bash
PC$ ssh-keygen -t ed25519 -f ~/.ssh/bongpal_deploy -N "" -C bongpal-deploy   # 저장소 밖에 둔다
서버$ cp ~/.ssh/authorized_keys ~/.ssh/authorized_keys.bak
서버$ echo 'command="/home/<계정>/bongpal/run-deploy.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty,no-user-rc <bongpal_deploy.pub 내용>' >> ~/.ssh/authorized_keys
```

이 키로 접속하면 어떤 명령을 보내도 `run-deploy.sh`만 실행된다. 손으로 접속해 시험하지 않는다(그 자체가
배포다). 첫 시험은 8단계의 Actions 실행이다.

## 6. GitHub 시크릿과 변수

```bash
PC$ gh secret list        # DEPLOY_HOST, DEPLOY_PORT, DEPLOY_USER, DEPLOY_SSH_KEY, DEPLOY_KNOWN_HOSTS
PC$ gh variable list      # DEPLOY_ENABLED=false, DEPLOY_PATH
```

시크릿 값은 읽을 수 없으므로, 서버나 키가 바뀌었거나 확실하지 않으면 다시 넣는다.

```bash
PC$ gh secret set DEPLOY_HOST --body '<주소>'
PC$ gh secret set DEPLOY_PORT --body '<포트>'
PC$ gh secret set DEPLOY_USER --body '<계정>'
PC$ gh secret set DEPLOY_SSH_KEY < ~/.ssh/bongpal_deploy
PC$ ssh-keygen -F <주소> | grep -v '^#' > /tmp/bongpal_known_hosts   # 이미 검증한 known_hosts에서 꺼낸다
PC$ ssh-keygen -lf /tmp/bongpal_known_hosts        # 1단계에서 확인한 지문과 같은지 대조
PC$ gh secret set DEPLOY_KNOWN_HOSTS < /tmp/bongpal_known_hosts && rm /tmp/bongpal_known_hosts
```

Actions에는 배포용 SSH 정보 말고 다른 비밀값(토큰, ChatGPT 로그인)을 넣지 않는다.

## 7. 배포 켜기

```bash
PC$ gh variable set DEPLOY_ENABLED --body true
PC$ gh workflow run ci.yml --ref main          # 코드 변경 없이 배포 job 실행
PC$ gh run watch $(gh run list --workflow ci.yml --limit 1 --json databaseId -q '.[0].databaseId')
```

## 8. 첫 배포 확인

- Actions 실행 요약이 "배포 완료"인지 본다. "배포 건너뜀"이나 "실패"를 성공으로 보지 않는다.
- 서버 상태 확인(접속은 확인 목적만):
  ```bash
  서버$ cd ~/bongpal/app && docker compose ps            # STATUS가 healthy
  서버$ docker compose logs --tail 50 bongpal            # "설정 해석 완료", "박봉팔 Discord 연결 완료"
  서버$ cat ~/bongpal/.last_good_sha
  ```
- 로그에 "설정 해석 실패"가 있으면 `.env`의 이름을 고친 뒤 `docker compose up -d`로 다시 만든다.
- Discord에서 `/status`(관리자), `/todo`를 실행해 본다.

## 9. Codex 로그인 (박봉팔 전용 계정)

컨테이너 안 `bongpal-ai` 사용자로 로그인한다. 인증 파일은 `bongpal_codex-home` 볼륨에만 남고, 봇 사용자는
읽을 수 없다. ChatGPT 보안 설정에서 기기 코드 로그인을 먼저 허용해야 한다.

```bash
서버$ cd ~/bongpal/app
서버$ docker compose exec -u bongpal-ai -e HOME=/home/bongpal-ai bongpal codex login --device-auth
서버$ docker compose exec -u bongpal-ai -e HOME=/home/bongpal-ai bongpal codex login status
서버$ docker compose exec bongpal sudo -n -H -u bongpal-ai /usr/local/bin/bongpal-codex 20 exec --help >/dev/null && echo OK   # 봇 사용자 경로 확인
```

그다음 `.env`에서 `AI_PROVIDER=codex`로 바꾸고 컨테이너를 다시 만든다(코드 배포가 아니라 설정 적용).

```bash
서버$ nano .env && docker compose up -d && docker compose ps
```

Discord에서 `/sync`를 한 번 실행하고 `/status`에서 analyze 단계가 OK인지 본다. `AI_AUTH`면 로그인을 다시,
`AI_USAGE_LIMIT`면 한도가 풀릴 때까지 기다린다(유료 API로 바꾸지 않는다). `AI_UNAVAILABLE`이 계속되면
`docker compose logs`로 확인한다. 컨테이너 안에서 Codex 샌드박스(bubblewrap)가 안 뜰 수 있다(CI 러너에서도
안 떴다). 이때 샌드박스를 끄는 설정으로 바꾸지 말고 `docs/CHECKLIST.md`의 해당 항목대로 확인한다.

## 10. 실제 동작 확인

`docs/CHECKLIST.md`를 위에서부터 체크한다. 특히 비공개 채널이 수집 대상에 없는지(`/channel list`의 자동 제외),
첫 카드와 목록, 아침 알림, `/review` 버튼, `/channel exclude`를 확인한다.

## 롤백과 비상 조치

- **자동 롤백**: 배포가 준비 확인에 실패하면 `deploy.sh`가 이전 커밋과 이번 배포 직전 DB 백업으로 되돌린다.
  Actions 요약이 "이전 버전으로 되돌림"이면 서버는 이전 버전으로 돌고 있다. 원인을 고쳐 다시 push한다.
- **코드 되돌리기(권장)**: 문제 커밋을 `git revert`해서 main에 push한다. 배포는 항상 Actions로 한다.
- **배포 멈추기**: `gh variable set DEPLOY_ENABLED --body false`.
- **봇 멈추기(비상)**: `서버$ cd ~/bongpal/app && docker compose stop`. 다시 켤 때 `docker compose up -d`.
- **DB를 특정 백업으로 복구**: `deploy/restore.sh`가 현재 DB를 먼저 백업하고, 봇을 멈춘 뒤 이미지 안
  Python으로 복구하고(남은 `-wal`/`-shm` 삭제), 다시 켠다.
  ```bash
  서버$ ls -1t ~/bongpal/backups/
  서버$ bash ~/bongpal/app/deploy/restore.sh ~/bongpal/backups/<백업 파일>
  ```
- `docker compose down -v`, `docker volume rm`은 DB와 Codex 인증을 지우므로 쓰지 않는다.
