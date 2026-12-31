#!/usr/bin/env bash
# 서버에서 실행되는 배포 스크립트. 서버의 run-deploy.sh(저장소 밖 고정 스크립트)가 배포 잠금을 잡고
# 저장소를 origin/main으로 맞춘 뒤 이 파일을 새 프로세스로 exec한다. 그래서 이 스크립트는 "코드가 이미
# 최신으로 갱신된 상태"를 전제로 한다.
#
# 절차: 잠금 -> 문서만 바뀌었으면 건너뜀 -> DB 온라인 백업 -> 빌드/기동 -> 준비 확인과 안정성 관찰
#       -> 실패 시 이전 커밋으로 되돌리고 DB 복구.
#
# 마지막 줄에 결과를 한 줄로 출력한다(GitHub Actions가 읽어 요약에 남긴다).
#   BONGPAL_DEPLOY_RESULT=deployed | skipped-docs-only | rolled-back | failed
set -euo pipefail

REPO_DIR="${BONGPAL_REPO_DIR:-$HOME/bongpal/app}"
BACKUP_DIR="${BONGPAL_BACKUP_DIR:-$HOME/bongpal/backups}"
LAST_GOOD_FILE="${BONGPAL_LAST_GOOD_FILE:-$HOME/bongpal/.last_good_sha}"
LOCK_FILE="${BONGPAL_LOCK_FILE:-$HOME/bongpal/.deploy.lock}"
KEEP_BACKUPS="${BONGPAL_KEEP_BACKUPS:-10}"
READY_TIMEOUT="${BONGPAL_READY_TIMEOUT:-180}"   # healthy가 될 때까지 기다리는 최대 초
STABLE_SECONDS="${BONGPAL_STABLE_SECONDS:-45}"  # healthy 이후 재시작 없이 버텨야 하는 초
POLL_SECONDS="${BONGPAL_POLL_SECONDS:-5}"
DB_IN_CONTAINER=/data/bongpal.db

result() {
  echo "BONGPAL_DEPLOY_RESULT=$1"
}

# --- 잠금: 배포가 겹치지 않게 한다 ------------------------------------------------
if [ -z "${BONGPAL_LOCK_HELD:-}" ]; then
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK_FILE"
    if ! flock -w 900 9; then
      echo "다른 배포가 15분 넘게 진행 중이라 중단합니다." >&2
      result failed
      exit 1
    fi
  else
    echo "경고: flock이 없어 서버 쪽 배포 잠금을 걸지 못했습니다." >&2
  fi
fi

cd "$REPO_DIR"
mkdir -p "$BACKUP_DIR"

CURR_SHA="$(git rev-parse HEAD)"
PREV_SHA=""
if [ -f "$LAST_GOOD_FILE" ]; then
  PREV_SHA="$(cat "$LAST_GOOD_FILE")"
fi

container_id() {
  docker compose ps -q bongpal 2>/dev/null || true
}

# --- 문서만 바뀌었으면 재시작하지 않는다 -------------------------------------------
# 비교 기준은 GitHub의 push 이전 커밋이 아니라 서버에 마지막으로 성공 배포된 커밋이다. 중간 push가
# 취소돼도 코드 변경이 빠지지 않는다.
if [ -n "$PREV_SHA" ] && [ -n "$(container_id)" ] && git cat-file -e "${PREV_SHA}^{commit}" 2>/dev/null; then
  if ! git diff --name-only "$PREV_SHA" "$CURR_SHA" | grep -qvE '^(docs/|[^/]+\.md$)'; then
    echo "마지막 배포($PREV_SHA) 이후 문서만 바뀌어 재시작하지 않습니다."
    result skipped-docs-only
    exit 0
  fi
fi

# 복구 도구는 롤백(git reset) 뒤에도 쓸 수 있게 지금 버전을 저장소 밖으로 복사해 둔다.
DBTOOL="$(mktemp)"
trap 'rm -f "$DBTOOL"' EXIT
cp "$REPO_DIR/src/bongpal/dbtool.py" "$DBTOOL"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_NAME="bongpal_${TS}.db"
BACKUP_FILE=""

backup_db() {
  local cid
  cid="$(container_id)"
  if [ -z "$cid" ]; then
    echo "실행 중인 컨테이너가 없어 백업을 건너뜁니다 (최초 배포로 추정)."
    return 0
  fi
  if ! docker compose exec -T bongpal python - backup "$DB_IN_CONTAINER" /data/_deploy_backup.db <"$DBTOOL"; then
    echo "DB 백업 실패, 배포를 중단합니다." >&2
    result failed
    exit 1
  fi
  docker cp "${cid}:/data/_deploy_backup.db" "$BACKUP_DIR/$BACKUP_NAME"
  chmod 600 "$BACKUP_DIR/$BACKUP_NAME"
  docker compose exec -T bongpal rm -f /data/_deploy_backup.db || true
  BACKUP_FILE="$BACKUP_DIR/$BACKUP_NAME"
  echo "백업 완료: $BACKUP_FILE"
  # 최근 KEEP_BACKUPS개만 남긴다.
  ls -1t "$BACKUP_DIR"/bongpal_*.db 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)) | xargs -r rm -f
}

inspect_field() {
  docker inspect -f "$2" "$1" 2>/dev/null || echo ""
}

# 준비 확인: 컨테이너 HEALTHCHECK가 healthy(봇이 Discord에 연결돼 heartbeat를 남김)가 된 뒤에도
# STABLE_SECONDS 동안 재시작 없이 healthy로 남아 있어야 성공이다. 크래시 루프는 재시작 횟수나
# 시작 시각이 바뀌는 것으로 잡는다. HEALTHCHECK가 없는 옛 이미지로 롤백한 경우에는 실행 상태와
# 재시작 여부만 본다.
wait_ready_and_stable() {
  local cid health waited=0 started restarts
  while :; do
    cid="$(container_id)"
    if [ -n "$cid" ]; then
      health="$(inspect_field "$cid" '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}')"
      if [ "$health" = "healthy" ]; then
        break
      fi
      if [ "$health" = "none" ] && [ "$(inspect_field "$cid" '{{.State.Running}}')" = "true" ]; then
        break
      fi
    fi
    if [ "$waited" -ge "$READY_TIMEOUT" ]; then
      echo "준비 시간 초과: ${READY_TIMEOUT}초 안에 healthy가 되지 않았습니다." >&2
      return 1
    fi
    sleep "$POLL_SECONDS"
    waited=$((waited + POLL_SECONDS))
  done

  started="$(inspect_field "$cid" '{{.State.StartedAt}}')"
  restarts="$(inspect_field "$cid" '{{.RestartCount}}')"
  echo "준비 완료. ${STABLE_SECONDS}초 동안 안정성을 관찰합니다."
  waited=0
  while [ "$waited" -lt "$STABLE_SECONDS" ]; do
    sleep "$POLL_SECONDS"
    waited=$((waited + POLL_SECONDS))
    if [ "$(container_id)" != "$cid" ]; then
      echo "관찰 중 컨테이너가 바뀌었습니다." >&2
      return 1
    fi
    if [ "$(inspect_field "$cid" '{{.State.Running}}')" != "true" ] \
      || [ "$(inspect_field "$cid" '{{.State.StartedAt}}')" != "$started" ] \
      || [ "$(inspect_field "$cid" '{{.RestartCount}}')" != "$restarts" ]; then
      echo "관찰 중 컨테이너가 멈추거나 재시작했습니다 (크래시 루프)." >&2
      return 1
    fi
    health="$(inspect_field "$cid" '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}')"
    if [ "$health" != "healthy" ] && [ "$health" != "none" ]; then
      echo "관찰 중 헬스체크 상태가 $health 로 바뀌었습니다." >&2
      return 1
    fi
  done
  return 0
}

# 봇을 멈춘 뒤 이미지 안 Python으로 복구한다. 남은 -wal/-shm 파일은 dbtool이 지운다.
restore_db() {
  if [ -z "$BACKUP_FILE" ] || [ ! -f "$BACKUP_FILE" ]; then
    echo "이번 배포에서 만든 백업이 없어 DB 복구를 건너뜁니다." >&2
    return 0
  fi
  docker compose stop bongpal || true
  # 백업 파일은 서버 계정 전용(600)이라 컨테이너에 마운트하지 않고 stdin으로 넣는다.
  docker compose run --rm --no-deps -T bongpal sh -c 'cat > /data/_restore.db' <"$BACKUP_FILE"
  docker compose run --rm --no-deps -T \
    bongpal python - restore /data/_restore.db "$DB_IN_CONTAINER" <"$DBTOOL"
  docker compose run --rm --no-deps -T bongpal rm -f /data/_restore.db
}

backup_db

if docker compose build && docker compose up -d && wait_ready_and_stable; then
  echo "$CURR_SHA" >"$LAST_GOOD_FILE"
  echo "배포 성공: $CURR_SHA"
  result deployed
  exit 0
fi

echo "배포 실패: 최근 로그" >&2
docker compose logs --tail 50 bongpal >&2 || true
echo "이전 버전으로 되돌립니다." >&2

if [ -z "$PREV_SHA" ]; then
  echo "이전에 성공한 배포가 없어 되돌릴 버전이 없습니다. 컨테이너를 멈춥니다." >&2
  docker compose stop bongpal || true
  result failed
  exit 1
fi

git reset --hard "$PREV_SHA"
if docker compose build && restore_db && docker compose up -d && wait_ready_and_stable; then
  echo "이전 버전으로 복구 완료: $PREV_SHA" >&2
  result rolled-back
else
  echo "복구마저 실패했습니다. 서버에서 docker compose logs와 백업 목록을 확인하세요." >&2
  result failed
fi
exit 1
