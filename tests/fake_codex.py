"""테스트용 가짜 codex. 같은 폴더의 mode.json으로 동작을 고르고, 받은 것을 record.jsonl에 남긴다.

실제 로그인이나 네트워크를 쓰지 않는다.
"""

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
mode_file = HERE / "mode.json"
modes = json.loads(mode_file.read_text(encoding="utf-8")) if mode_file.exists() else ["ok"]
counter = HERE / "count.txt"
n = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(n + 1))
mode = modes[min(n, len(modes) - 1)]

argv = sys.argv[1:]
prompt = sys.stdin.buffer.read().decode("utf-8")
record = {
    "argv": argv,
    "cwd": os.getcwd(),
    "cwd_entries": os.listdir(os.getcwd()),
    "env": dict(os.environ),
    "stdin": prompt,
}
with open(HERE / "record.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps(record, ensure_ascii=False) + "\n")

out = argv[argv.index("-o") + 1] if "-o" in argv else None
if mode == "ok":
    Path(out).write_text(json.dumps({"actions": []}), encoding="utf-8")
    sys.exit(0)
if mode == "auth":
    print("Error: Not logged in. Please run `codex login`.", file=sys.stderr)
    sys.exit(1)
if mode == "usage":
    print("You've hit your usage limit. Try again in 3 hours.", file=sys.stderr)
    sys.exit(1)
if mode == "timeout":
    time.sleep(30)
    sys.exit(0)
if mode == "wrapper_timeout":  # deploy/bongpal-codex가 시간 초과로 끝낼 때의 종료 코드
    sys.exit(124)
if mode == "invalid":
    Path(out).write_text("이건 JSON이 아님", encoding="utf-8")
    sys.exit(0)
if mode == "no_output":
    sys.exit(0)
print("something unexpected", file=sys.stderr)
sys.exit(3)
