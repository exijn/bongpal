#!/usr/bin/env bash
# 서버에서 실행되는 배포 스크립트. 서버의 run-deploy.sh(저장소 밖, 수정 불가 고정 스크립트)가
# git reset으로 이 파일을 최신 버전으로 맞춘 뒤 새 프로세스로 exec해서 실행한다.
# 그래서 이 스크립트는 "코드가 이미 최신으로 갱신된 상태"를 전제로 한다.
#
# 절차: DB 온라인 백업 -> 빌드/기동 -> 헬스체크 -> 실패 시 이전 커밋과 DB로 복구.
set -euo pipefail

REPO_DIR="${BONGPAL_REPO_DIR:-$HOME/bongpal/app}"
BACKUP_DIR="${BONGPAL_BACKUP_DIR:-$HOME/bongpal/backups}"
LAST_GOOD_FILE="${BONGPAL_LAST_GOOD_FILE:-$HOME/bongpal/.last_good_sha}"
KEEP_BACKUPS=10

cd "$REPO_DIR"
mkdir -p "$BACKUP_DIR"

CURR_SHA="$(git rev-parse HEAD)"
PREV_SHA=""
if [ -f "$LAST_GOOD_FILE" ]; then
  PREV_SHA="$(cat "$LAST_GOOD_FILE")"
fi

TS="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_FILE="$BACKUP_DIR/bongpal_${TS}.db"

backup_db() {
  local cid
  cid="$(docker compose ps -q bongpal || true)"
  if [ -z "$cid" ]; then
    echo "실행 중인 컨테이너가 없어 백업을 건너뜁니다 (최초 배포로 추정)."
    return 0
  fi
  docker compose exec -T bongpal python -c "
import shutil, sqlite3
src = sqlite3.connect('/data/bongpal.db')
dst = sqlite3.connect('/data/_deploy_backup.db')
with dst:
    src.backup(dst)
src.close()
dst.close()
" || { echo "DB 백업 실패, 배포를 중단합니다." >&2; exit 1; }
  docker cp "${cid}:/data/_deploy_backup.db" "$BACKUP_FILE"
  docker compose exec -T bongpal rm -f /data/_deploy_backup.db || true
  echo "백업 완료: $BACKUP_FILE"
  ls -t "$BACKUP_DIR"/bongpal_*.db 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)) | xargs -r rm -f
}

health_check() {
  local cid state
  for _ in $(seq 1 10); do
    cid="$(docker compose ps -q bongpal || true)"
    if [ -n "$cid" ]; then
      state="$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null || echo false)"
      if [ "$state" = "true" ]; then
        return 0
      fi
    fi
    sleep 3
  done
  return 1
}

restore_db() {
  if [ ! -f "$BACKUP_FILE" ]; then
    echo "복구할 백업이 없습니다. 수동 확인이 필요합니다." >&2
    return 1
  fi
  docker compose down
  docker run --rm \
    -v "bongpal_bongpal-data:/data" \
    -v "$BACKUP_DIR:/backup:ro" \
    busybox cp "/backup/$(basename "$BACKUP_FILE")" /data/bongpal.db
}

backup_db

if docker compose build && docker compose up -d && health_check; then
  echo "$CURR_SHA" >"$LAST_GOOD_FILE"
  echo "배포 성공: $CURR_SHA"
  exit 0
fi

echo "배포 실패, 이전 버전으로 되돌립니다." >&2

if [ -n "$PREV_SHA" ]; then
  git reset --hard "$PREV_SHA"
fi
restore_db || true

if docker compose up -d --build && health_check; then
  echo "이전 버전으로 복구 완료: ${PREV_SHA:-불명}" >&2
else
  echo "복구마저 실패했습니다. 서버에 직접 접속해 docker compose logs로 확인하세요." >&2
fi
exit 1
