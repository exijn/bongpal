#!/usr/bin/env bash
# deploy.sh 테스트용 가짜 docker. 상태는 $FAKE_STATE 디렉터리의 파일로 흉내 낸다.
#   FAKE_CRASH_SHAS: 이 커밋으로 띄운 컨테이너는 healthy가 됐다가 계속 재시작한다(크래시 루프).
#   FAKE_NEVER_READY_SHAS: 이 커밋으로 띄운 컨테이너는 healthy가 되지 않는다.
set -u
S="$FAKE_STATE"
echo "$*" >>"$S/calls"

if [ "$1" = "compose" ]; then
  shift
  case "$1" in
    ps)
      [ -f "$S/running" ] && echo "cid-$(cat "$S/gen")"
      exit 0 ;;
    exec)
      args="$*"
      if [[ "$args" == *"python - backup"* ]]; then
        cat >/dev/null
        [ -n "${FAKE_BACKUP_FAIL:-}" ] && exit 1
        touch "$S/inner_backup"
      fi
      exit 0 ;;
    build) exit 0 ;;
    up)
      gen=$(( $(cat "$S/gen" 2>/dev/null || echo 0) + 1 ))
      echo "$gen" >"$S/gen"
      git rev-parse HEAD >"$S/version"
      echo 0 >"$S/inspects"
      touch "$S/running"
      exit 0 ;;
    stop|down) rm -f "$S/running"; exit 0 ;;
    run)
      cat >/dev/null
      echo "restore $(cat "$S/version" 2>/dev/null)" >>"$S/restores"
      exit 0 ;;
    logs) echo "(가짜 로그)"; exit 0 ;;
  esac
  exit 0
fi

case "$1" in
  cp) touch "${@: -1}"; exit 0 ;;
  inspect)
    fmt="$3"
    version="$(cat "$S/version")"
    n=$(( $(cat "$S/inspects") + 1 )); echo "$n" >"$S/inspects"
    restarts=0; health=healthy
    if [[ " ${FAKE_CRASH_SHAS:-} " == *" $version "* ]]; then
      restarts=$(( n / 3 ))
    fi
    if [[ " ${FAKE_NEVER_READY_SHAS:-} " == *" $version "* ]]; then
      health=starting
    fi
    case "$fmt" in
      *Health*) echo "$health" ;;
      *Running*) [ -f "$S/running" ] && echo true || echo false ;;
      *StartedAt*) echo "t$restarts" ;;
      *RestartCount*) echo "$restarts" ;;
    esac
    exit 0 ;;
esac
exit 0
