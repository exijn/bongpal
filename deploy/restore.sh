#!/usr/bin/env bash
# 서버에서 실행하는 수동 DB 복구. 봇을 멈추고, 백업으로 교체하고(남은 -wal/-shm 삭제), 다시 켠다.
#   bash ~/bongpal/app/deploy/restore.sh ~/bongpal/backups/<백업 파일>
set -euo pipefail
REPO_DIR="${BONGPAL_REPO_DIR:-$HOME/bongpal/app}"
BACKUP_FILE="${1:?복구할 백업 파일 경로를 주세요}"
[ -f "$BACKUP_FILE" ] || { echo "백업 파일이 없습니다: $BACKUP_FILE" >&2; exit 1; }

cd "$REPO_DIR"
if docker compose ps -q bongpal | grep -q .; then
  echo "복구 전에 현재 DB를 백업합니다."
  bash deploy/backup.sh
fi
docker compose stop bongpal
docker compose run --rm --no-deps -T bongpal sh -c 'cat > /data/_restore.db' <"$BACKUP_FILE"
docker compose run --rm --no-deps -T bongpal \
  python -m bongpal.dbtool restore /data/_restore.db /data/bongpal.db
docker compose run --rm --no-deps -T bongpal rm -f /data/_restore.db
docker compose up -d
docker compose ps
