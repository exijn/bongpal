#!/usr/bin/env bash
# CI에서 Docker 이미지를 빌드한 뒤 운영에 필요한 성질을 점검한다. 비밀값, 실제 Discord, 실제 Codex
# 로그인은 쓰지 않는다. 사용: deploy/image-check.sh [이미지 태그]
set -euo pipefail

IMAGE="${1:-bongpal:ci}"
FAILED=0
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1" >&2; FAILED=1; }
run() { docker run --rm --entrypoint "" "$@"; }

echo "== 사용자와 도구"
[ "$(run "$IMAGE" id -un)" = "bongpal" ] && pass "기본 사용자는 bongpal" || fail "기본 사용자가 bongpal이 아님"
run "$IMAGE" codex --version >/dev/null && pass "codex 실행 파일" || fail "codex 실행 파일 없음"
run "$IMAGE" sudo -n -H -u bongpal-ai /usr/local/bin/codex --version >/dev/null \
  && pass "bongpal은 codex만 bongpal-ai로 실행할 수 있다" || fail "sudo로 codex 실행 실패"

echo "== sudo 규칙이 좁은지"
run "$IMAGE" sudo -n -u bongpal-ai /bin/sh -c true 2>/dev/null \
  && fail "bongpal-ai로 셸 실행이 허용됨" || pass "bongpal-ai로 다른 명령은 거부"
run "$IMAGE" sudo -n -u root /usr/local/bin/codex --version 2>/dev/null \
  && fail "root로 실행이 허용됨" || pass "root로는 거부"

echo "== 파일 분리"
run "$IMAGE" ls /home/bongpal-ai/.codex 2>/dev/null \
  && fail "봇 사용자가 Codex 인증 폴더를 읽을 수 있음" || pass "봇 사용자는 Codex 인증 폴더를 못 읽음"
run --user bongpal-ai "$IMAGE" ls /data 2>/dev/null \
  && fail "bongpal-ai가 /data를 읽을 수 있음" || pass "bongpal-ai는 /data를 못 읽음"

echo "== 봇 환경 변수(/proc/<pid>/environ) 분리"
cid="$(docker run -d --entrypoint "" -e DISCORD_BOT_TOKEN=fake-token-for-ci "$IMAGE" sleep 60)"
if docker exec --user bongpal-ai "$cid" cat /proc/1/environ 2>/dev/null | tr '\0' '\n' | grep -q fake-token-for-ci; then
  fail "bongpal-ai가 봇 프로세스 환경 변수를 읽음"
else
  pass "bongpal-ai는 봇 프로세스 환경 변수를 못 읽음"
fi
docker rm -f "$cid" >/dev/null

echo "== 설정 누락 시 이름만 알리고 종료"
out="$(docker run --rm -e DISCORD_BOT_TOKEN=fake-secret-value "$IMAGE" 2>&1 || true)"
if echo "$out" | grep -q "SERVER" && ! echo "$out" | grep -q "fake-secret-value"; then
  pass "필수 변수 이름만 출력"
else
  fail "필수 변수 누락 처리 이상"
fi

echo "== 헬스체크"
run "$IMAGE" python -m bongpal.health && fail "heartbeat 없이 healthy" || pass "heartbeat 없으면 unhealthy"
run "$IMAGE" sh -c 'python -c "from bongpal import health; health.beat()" && python -m bongpal.health' \
  && pass "heartbeat 있으면 healthy" || fail "heartbeat가 있어도 unhealthy"
docker inspect -f '{{json .Config.Healthcheck.Test}}' "$IMAGE" | grep -q bongpal.health \
  && pass "이미지에 HEALTHCHECK" || fail "이미지에 HEALTHCHECK 없음"

echo "== DB 백업/복구 도구"
if docker run --rm -i --entrypoint "" "$IMAGE" sh -s >/dev/null <<'EOF'
set -e
python - <<'PY'
import sqlite3
c = sqlite3.connect("/data/bongpal.db")
c.execute("PRAGMA journal_mode=WAL")
c.execute("CREATE TABLE t (v)")
c.execute("INSERT INTO t VALUES (1)")
c.commit()
PY
python -m bongpal.dbtool backup /data/bongpal.db /data/b.db
python -m bongpal.dbtool restore /data/b.db /data/bongpal.db
python -m bongpal.dbtool check /data/bongpal.db
EOF
then pass "dbtool 백업/복구"; else fail "dbtool 백업/복구 실패"; fi

echo "== 컨테이너를 다시 만들어도 DB와 인증이 유지되는지 (compose 볼륨)"
workdir="$(mktemp -d)"
cp compose.yaml "$workdir/"
printf 'DISCORD_BOT_TOKEN=x\nSERVER=x\nMEMBER_ROLE=x\nADMIN_ROLES=x\nOUTPUT_CHANNEL=x\n' >"$workdir/.env"
compose() { docker compose -p bongpal-ci -f "$workdir/compose.yaml" --project-directory "$workdir" "$@"; }
export BONGPAL_IMAGE="$IMAGE"
compose run --rm --no-deps -T bongpal sh -c 'echo db >/data/persist.txt' >/dev/null
compose run --rm --no-deps -T -u bongpal-ai bongpal sh -c 'echo auth >/home/bongpal-ai/.codex/persist.txt' >/dev/null
compose down >/dev/null 2>&1 || true
if compose run --rm --no-deps -T bongpal cat /data/persist.txt | grep -q db \
  && compose run --rm --no-deps -T -u bongpal-ai bongpal cat /home/bongpal-ai/.codex/persist.txt | grep -q auth; then
  pass "볼륨 유지"
else
  fail "컨테이너를 다시 만든 뒤 볼륨 내용이 사라짐"
fi
compose down -v >/dev/null 2>&1 || true
rm -rf "$workdir"

echo "== 복구 스크립트(deploy/restore.sh)가 실제 볼륨의 DB를 바꾸는지"
tmpd="$(mktemp -d)"
python3 - "$tmpd/backup.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("CREATE TABLE t (v)")
c.execute("INSERT INTO t VALUES (42)")
c.commit()
PY
chmod 600 "$tmpd/backup.db"
created_env=""
if [ ! -f .env ]; then
  printf 'DISCORD_BOT_TOKEN=x\nSERVER=x\nMEMBER_ROLE=x\nADMIN_ROLES=x\nOUTPUT_CHANNEL=x\n' >.env
  created_env=1
fi
export COMPOSE_PROJECT_NAME=bongpal-restore-ci
check_restored() {
  docker compose run --rm --no-deps -T bongpal python -c \
    "import sqlite3; print(sqlite3.connect('/data/bongpal.db').execute('select v from t').fetchone()[0])"
}
if BONGPAL_REPO_DIR="$PWD" bash deploy/restore.sh "$tmpd/backup.db" >/dev/null 2>&1 \
  && check_restored | grep -q 42; then
  pass "restore.sh로 복구"
else
  fail "restore.sh 복구 실패"
fi
docker compose down -v >/dev/null 2>&1 || true
unset COMPOSE_PROJECT_NAME
[ -n "$created_env" ] && rm -f .env
rm -rf "$tmpd"

echo "== (참고) 컨테이너 안 Codex 샌드박스"
if sandbox_out="$(run "$IMAGE" sudo -n -H -u bongpal-ai /usr/local/bin/codex sandbox -- /bin/true 2>&1)"; then
  echo "INFO: CI 러너에서 codex 샌드박스가 시작됨"
else
  echo "WARN: CI 러너에서 codex 샌드박스가 시작되지 않음. 서버에서 다시 확인해야 한다 (CHECKLIST)."
  echo "$sandbox_out" | head -n 8 | sed 's/^/  | /'
fi

exit "$FAILED"
