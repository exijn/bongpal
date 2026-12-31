"""deploy/deploy.sh 시나리오 테스트. 실제 docker 대신 tests/fake_docker.sh를 PATH에 둔다."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _find_bash() -> str | None:
    if os.name == "nt":
        for candidate in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files (x86)\Git\bin\bash.exe",
        ):
            if Path(candidate).is_file():
                return candidate
        return None
    return shutil.which("bash")


BASH = _find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="bash가 없어 배포 스크립트를 실행할 수 없음")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, path: str, content: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"change {path}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def env(tmp_path: Path):
    repo = tmp_path / "app"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "src" / "bongpal").mkdir(parents=True)
    shutil.copy(ROOT / "src" / "bongpal" / "dbtool.py", repo / "src" / "bongpal" / "dbtool.py")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "docker"
    fake.write_bytes((ROOT / "tests" / "fake_docker.sh").read_bytes())
    fake.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()

    variables = {
        "BONGPAL_REPO_DIR": str(repo),
        "BONGPAL_BACKUP_DIR": str(tmp_path / "backups"),
        "BONGPAL_LAST_GOOD_FILE": str(tmp_path / "last_good"),
        "BONGPAL_LOCK_HELD": "1",
        "BONGPAL_READY_TIMEOUT": "2",
        "BONGPAL_STABLE_SECONDS": "2",
        "BONGPAL_POLL_SECONDS": "1",
        "FAKE_STATE": str(state),
    }
    return {"repo": repo, "bindir": bindir, "state": state, "tmp": tmp_path, "vars": variables}


def _posix(path: str) -> str:
    """Windows 경로를 Git Bash가 이해하는 경로로 바꾼다."""
    if os.name != "nt":
        return path
    p = Path(path)
    return "/" + p.drive[0].lower() + p.as_posix()[2:]


def _run(env, **extra: str) -> subprocess.CompletedProcess:
    variables = {**env["vars"], **extra}
    exports = " ".join(
        f"{k}='{_posix(v) if k.startswith('BONGPAL_') and k.endswith(('DIR', 'FILE')) else v}'"
        for k, v in variables.items()
    )
    if os.name == "nt":
        exports = exports.replace(f"FAKE_STATE='{variables['FAKE_STATE']}'", "")
        exports += f" FAKE_STATE='{_posix(variables['FAKE_STATE'])}'"
    script = _posix(str(ROOT / "deploy" / "deploy.sh"))
    cmd = f'export PATH="{_posix(str(env["bindir"]))}:$PATH" {exports}; bash "{script}"'
    return subprocess.run([BASH, "-c", cmd], capture_output=True, text=True, encoding="utf-8")


def _result(proc: subprocess.CompletedProcess) -> str:
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("BONGPAL_DEPLOY_RESULT=")]
    assert lines, proc.stdout + proc.stderr
    return lines[-1].split("=", 1)[1]


def _last_good(env) -> str | None:
    path = Path(env["vars"]["BONGPAL_LAST_GOOD_FILE"])
    return path.read_text().strip() if path.exists() else None


def test_first_deploy_succeeds_and_records_last_good(env) -> None:
    sha = _commit(env["repo"], "src/app.py", "v1")
    proc = _run(env)
    assert proc.returncode == 0, proc.stderr
    assert _result(proc) == "deployed"
    assert _last_good(env) == sha


def test_crash_loop_is_detected_and_rolled_back_with_db_restore(env) -> None:
    good = _commit(env["repo"], "src/app.py", "v1")
    assert _run(env).returncode == 0
    bad = _commit(env["repo"], "src/app.py", "v2-crash")

    proc = _run(env, FAKE_CRASH_SHAS=bad)

    assert proc.returncode == 1
    assert _result(proc) == "rolled-back"
    assert "크래시 루프" in proc.stderr
    assert _last_good(env) == good
    assert _git(env["repo"], "rev-parse", "HEAD") == good
    restores = (env["state"] / "restores").read_text()
    assert f"restore {bad}" in restores  # 이전 버전 컨테이너를 띄우기 전에 복구한다
    assert list((env["tmp"] / "backups").glob("bongpal_*.db"))


def test_never_ready_times_out_and_rolls_back(env) -> None:
    good = _commit(env["repo"], "src/app.py", "v1")
    assert _run(env).returncode == 0
    bad = _commit(env["repo"], "src/app.py", "v2-hang")

    proc = _run(env, FAKE_NEVER_READY_SHAS=bad)

    assert _result(proc) == "rolled-back"
    assert "준비 시간 초과" in proc.stderr
    assert _last_good(env) == good


def test_failed_first_deploy_has_nothing_to_roll_back(env) -> None:
    bad = _commit(env["repo"], "src/app.py", "v1-crash")
    proc = _run(env, FAKE_CRASH_SHAS=bad)
    assert proc.returncode == 1
    assert _result(proc) == "failed"
    assert _last_good(env) is None


def test_docs_only_change_since_last_good_is_skipped(env) -> None:
    _commit(env["repo"], "src/app.py", "v1")
    assert _run(env).returncode == 0
    calls_before = (env["state"] / "calls").read_text().count("compose up")
    _commit(env["repo"], "docs/NOTE.md", "doc")
    _commit(env["repo"], "README.md", "readme")

    proc = _run(env)

    assert proc.returncode == 0
    assert _result(proc) == "skipped-docs-only"
    assert (env["state"] / "calls").read_text().count("compose up") == calls_before


def test_code_change_after_docs_change_is_deployed(env) -> None:
    _commit(env["repo"], "src/app.py", "v1")
    assert _run(env).returncode == 0
    _commit(env["repo"], "src/app.py", "v2")
    sha = _commit(env["repo"], "docs/NOTE.md", "doc")  # 마지막 push는 문서뿐

    proc = _run(env)

    assert _result(proc) == "deployed"
    assert _last_good(env) == sha


def test_backup_failure_aborts_before_touching_running_container(env) -> None:
    _commit(env["repo"], "src/app.py", "v1")
    assert _run(env).returncode == 0
    _commit(env["repo"], "src/app.py", "v2")
    ups = (env["state"] / "calls").read_text().count("compose up")

    proc = _run(env, FAKE_BACKUP_FAIL="1")

    assert proc.returncode == 1
    assert _result(proc) == "failed"
    assert (env["state"] / "calls").read_text().count("compose up") == ups
