#!/usr/bin/env bash
# CI에서 실제 Docker로 deploy/deploy.sh를 끝까지 돌려 본다. Discord 대신 heartbeat만 남기는 가짜 봇을
# compose.override.yaml로 띄운다. 시나리오:
#   1) 정상 버전 최초 배포            -> deployed
#   2) healthy가 됐다가 죽는 버전     -> 크래시 루프 감지, 이전 버전 + DB 백업으로 rolled-back
#   3) 문서만 바꾼 커밋               -> skipped-docs-only
# 비밀값은 쓰지 않는다. 사용: deploy/deploy-check.sh (저장소 루트에서)
set -euo pipefail

SRC="$(pwd)"
WORK="$(mktemp -d)"
APP="$WORK/app"
FAILED=0
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1" >&2; FAILED=1; }

export COMPOSE_PROJECT_NAME=bongpal-deploy-ci
export BONGPAL_IMAGE=bongpal:deploy-ci
export BONGPAL_REPO_DIR="$APP"
export BONGPAL_BACKUP_DIR="$WORK/backups"
export BONGPAL_LAST_GOOD_FILE="$WORK/last_good"
export BONGPAL_LOCK_FILE="$WORK/deploy.lock"
export BONGPAL_STABLE_SECONDS=40
export BONGPAL_READY_TIMEOUT=150

cleanup() {
  (cd "$APP" 2>/dev/null && docker compose down -v >/dev/null 2>&1) || true
  rm -rf "$WORK"
}
trap cleanup EXIT

git clone -q "$SRC" "$APP"
cd "$APP"
git config user.email ci@example.invalid
git config user.name ci
printf 'DISCORD_BOT_TOKEN=x\nSERVER=x\nMEMBER_ROLE=x\nADMIN_ROLES=x\nOUTPUT_CHANNEL=x\n' >.env

cat >src/fakebot.py <<'PY'
"""CI용 가짜 봇: DB에 버전을 기록하고 heartbeat를 남긴다. FAKE_MODE=crash면 healthy가 된 뒤 죽는다."""
import os, sqlite3, sys, time
from bongpal import health

mode = os.environ.get("FAKE_MODE", "good")
conn = sqlite3.connect("/data/bongpal.db")
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("CREATE TABLE IF NOT EXISTS marks (v TEXT)")
conn.execute("INSERT INTO marks VALUES (?)", (mode,))
conn.commit()
health.clear()
started = time.time()
while True:
    health.beat()
    if mode == "crash" and time.time() - started > 25:
        sys.exit(1)
    time.sleep(5)
PY

override() {
  cat >compose.override.yaml <<EOF
services:
  bongpal:
    command: ["python", "/app/src/fakebot.py"]
    environment:
      FAKE_MODE: "$1"
EOF
}

deploy() {
  local out
  out="$(bash deploy/deploy.sh 2>&1 || true)"
  echo "$out" | sed 's/^/  | /' >&2
  echo "$out" | grep -E '^BONGPAL_DEPLOY_RESULT=' | tail -n 1 | cut -d= -f2
}

marks() {
  docker compose exec -T bongpal python -c \
    "import sqlite3; print(','.join(r[0] for r in sqlite3.connect('/data/bongpal.db').execute('select v from marks')))"
}

echo "== 1) 정상 버전 최초 배포"
override good
git add -A && git commit -qm "good"
GOOD="$(git rev-parse HEAD)"
[ "$(deploy)" = "deployed" ] && pass "최초 배포" || fail "최초 배포 실패"
[ "$(cat "$BONGPAL_LAST_GOOD_FILE" 2>/dev/null)" = "$GOOD" ] && pass "last_good 기록" || fail "last_good 없음"

echo "== 2) 크래시 루프 버전"
override crash
git add -A && git commit -qm "crash"
result="$(deploy)"
[ "$result" = "rolled-back" ] && pass "크래시 루프 감지 후 롤백" || fail "롤백 결과가 아님: $result"
[ "$(git rev-parse HEAD)" = "$GOOD" ] && pass "코드가 이전 버전" || fail "코드가 이전 버전이 아님"
[ "$(cat "$BONGPAL_LAST_GOOD_FILE")" = "$GOOD" ] && pass "last_good 유지" || fail "last_good 바뀜"
m="$(marks)"
case "$m" in
  *crash*) fail "DB에 실패 버전이 남긴 기록이 있음 ($m)" ;;
  good*) pass "DB가 배포 전 백업으로 복구됨 ($m)" ;;
  *) fail "DB 상태 이상 ($m)" ;;
esac
docker compose exec -T bongpal sh -c 'ls /data' | grep -q '_restore.db' \
  && fail "복구 임시 파일이 남음" || pass "복구 임시 파일 정리"
ls "$BONGPAL_BACKUP_DIR"/bongpal_*.db >/dev/null 2>&1 && pass "백업 파일 생성" || fail "백업 파일 없음"

echo "== 3) 문서만 바뀐 커밋"
# 롤백으로 HEAD는 이미 정상 버전이다. 그 위에 문서만 바꾼 커밋을 올린다.
echo "문서" >docs/CI_NOTE.md
git add -A && git commit -qm "docs"
[ "$(deploy)" = "skipped-docs-only" ] && pass "문서만 변경은 건너뜀" || fail "문서만 변경인데 배포함"

exit "$FAILED"
