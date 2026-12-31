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

echo "== sudo 규칙이 좁은지"
run "$IMAGE" sudo -n -u bongpal-ai /bin/sh -c true 2>/dev/null \
  && fail "bongpal-ai로 셸 실행이 허용됨" || pass "bongpal-ai로 다른 명령은 거부"
run "$IMAGE" sudo -n -u bongpal-ai /usr/local/bin/codex --version 2>/dev/null \
  && fail "시간 제한 래퍼 없이 codex 실행이 허용됨" || pass "codex 직접 실행은 거부"
run "$IMAGE" sudo -n -u root /usr/local/bin/bongpal-codex 5 exec --help 2>/dev/null \
  && fail "root로 실행이 허용됨" || pass "root로는 거부"
run "$IMAGE" sudo -n -H -u bongpal-ai /usr/local/bin/bongpal-codex 20 exec --help >/dev/null \
  && pass "래퍼로 codex exec 실행" || fail "래퍼로 codex exec 실행 실패"
for bad in "5 login" "0 exec" "abc exec" "exec"; do
  # shellcheck disable=SC2086
  rc=0; run "$IMAGE" sudo -n -H -u bongpal-ai /usr/local/bin/bongpal-codex $bad 2>/dev/null || rc=$?
  [ "$rc" -eq 64 ] && pass "래퍼가 '$bad' 거부" || fail "래퍼가 '$bad'를 거부하지 않음 ($rc)"
done
[ "$(run "$IMAGE" stat -c '%U:%a' /usr/local/bin/bongpal-codex)" = "root:755" ] \
  && pass "래퍼는 root 소유, 쓰기 불가" || fail "래퍼 소유자/권한 이상"

CODEX_COMMAND="$(sed -n 's/^ *CODEX_COMMAND: "\(.*\)"$/\1/p' compose.yaml)"
echo "== 운영과 같은 codex exec 인자를 고정한 바이너리가 받아들이는지 (로그인 없음)"
if docker run --rm -i --entrypoint "" -e CODEX_COMMAND="$CODEX_COMMAND" "$IMAGE" python - <<'PY'
import os, subprocess, sys, tempfile
from bongpal.ai.codex import CodexProvider, classify_failure

work, out = tempfile.mkdtemp(), tempfile.mkdtemp()
os.chmod(work, 0o711)
os.chmod(out, 0o733)
ok = True
for model in (None, "some-model"):
    p = CodexProvider(command=os.environ["CODEX_COMMAND"], timeout_seconds=30, model=model)
    argv = p.build_argv(work, out + "/result.json")
    r = subprocess.run(argv, input=b"x", capture_output=True, cwd=work)
    err = r.stderr.decode("utf-8", "replace")
    print(f"  | model={model} rc={r.returncode} {err.strip()[:200]}")
    # 로그인이 없으므로 "로그인 필요"로 끝나야 정상이다. 인자 오류는 종료 코드 2다.
    ok = ok and r.returncode == 1 and classify_failure(1, err) == "AUTH"
bad = subprocess.run([*argv[:-1], "--no-such-flag", "-"], input=b"x", capture_output=True, cwd=work)
print(f"  | 없는 플래그 rc={bad.returncode}")
sys.exit(0 if ok and bad.returncode == 2 else 1)
PY
then pass "codex 인자"; else fail "codex가 인자를 거부하거나 로그인 오류가 아닌 이유로 실패"; fi

echo "== 시간 초과 뒤 bongpal-ai 프로세스가 남지 않는지"
fakedir="$(mktemp -d)"
cid="$(docker run -d --init --entrypoint "" -e CODEX_COMMAND="$CODEX_COMMAND" "$IMAGE" sleep 300)"
docker exec -i -u root "$cid" sh -c 'cat >/usr/local/bin/codex && chmod 755 /usr/local/bin/codex' <<'EOF'
#!/bin/sh
# TERM을 무시하고, 다른 세션에도 TERM을 무시하는 자식을 남기는 최악의 codex
trap '' TERM
echo started >>/tmp/fake-codex-started
setsid sh -c 'trap "" TERM; while :; do sleep 100; done' &
while :; do sleep 100; done
EOF
ai_procs() { docker exec "$cid" sh -c "grep -lsE '^Uid:[[:space:]]+1001' /proc/[0-9]*/status | wc -l"; }
docker exec -i "$cid" python - <<'PY' >"$fakedir/result" 2>/dev/null &
import asyncio, os
from bongpal.ai.codex import CodexProvider
from bongpal.ai.provider import ProviderError

p = CodexProvider(command=os.environ["CODEX_COMMAND"], timeout_seconds=4)
try:
    asyncio.run(p.analyze("x"))
    print("NO_ERROR")
except ProviderError as exc:
    print(exc.kind)
PY
runner=$!
sleep 3
during="$(ai_procs)"
wait "$runner" || true
after="$(ai_procs)"
starts="$(docker exec "$cid" sh -c 'wc -l </tmp/fake-codex-started')"
echo "  | 실행 중 ${during}개, 종료 후 ${after}개, 실행 횟수 ${starts}, 결과 $(cat "$fakedir/result")"
[ "$during" -ge 4 ] && pass "실행 중에는 프로세스가 보인다(점검 자체 확인)" || fail "가짜 codex가 실행되지 않음"
[ "$after" -eq 0 ] && pass "시간 초과 뒤 남은 프로세스 없음" || fail "시간 초과 뒤 프로세스가 남음"
[ "$(cat "$fakedir/result")" = "TIMEOUT" ] && [ "$starts" -eq 2 ] \
  && pass "TIMEOUT으로 분류하고 한 번 재시도" || fail "시간 초과 분류 이상"
docker rm -f "$cid" >/dev/null
rm -rf "$fakedir"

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
if sandbox_out="$(run --user bongpal-ai -e HOME=/home/bongpal-ai "$IMAGE" codex sandbox -- /bin/true 2>&1)"; then
  echo "INFO: CI 러너에서 codex 샌드박스가 시작됨"
else
  echo "WARN: CI 러너에서 codex 샌드박스가 시작되지 않음. 서버에서 다시 확인해야 한다 (CHECKLIST)."
  echo "$sandbox_out" | head -n 8 | sed 's/^/  | /'
fi

exit "$FAILED"
