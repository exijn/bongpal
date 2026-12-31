#!/usr/bin/env bash
# 서버에서 실행하는 DB 온라인 백업. 봇을 멈추지 않는다. cron으로 돌려도 된다.
#   bash ~/bongpal/app/deploy/backup.sh            # ~/bongpal/backups/manual_<시각>.db
# 복구 절차는 README의 "백업과 복구"를 따른다(봇을 멈춘 뒤 dbtool restore).
set -euo pipefail
REPO_DIR="${BONGPAL_REPO_DIR:-$HOME/bongpal/app}"
BACKUP_DIR="${BONGPAL_BACKUP_DIR:-$HOME/bongpal/backups}"
KEEP="${BONGPAL_KEEP_MANUAL_BACKUPS:-14}"

cd "$REPO_DIR"
mkdir -p "$BACKUP_DIR"
cid="$(docker compose ps -q bongpal)"
if [ -z "$cid" ]; then
  echo "실행 중인 컨테이너가 없습니다." >&2
  exit 1
fi
name="manual_$(date -u +%Y%m%dT%H%M%SZ).db"
docker compose exec -T bongpal python - backup /data/bongpal.db "/data/$name" <src/bongpal/dbtool.py
docker cp "${cid}:/data/$name" "$BACKUP_DIR/$name"
docker compose exec -T bongpal rm -f "/data/$name"
chmod 600 "$BACKUP_DIR/$name"
ls -1t "$BACKUP_DIR"/manual_*.db 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f
echo "백업 완료: $BACKUP_DIR/$name"
