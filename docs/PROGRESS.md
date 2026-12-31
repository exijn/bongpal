# 진행 상황

세션을 시작하면 이 파일부터 읽는다. 작업 커밋마다 갱신한다.

## 현재 상태

- 완료: T1, T2, T3 전 사전 수정 (a) 공개 범위 실효 권한, (b) 제안 테이블 계획, (c) 배포 준비 확인/잠금/복구
- 다음 단계: T3 메시지 수집. `channel_exclusions` 테이블과 ENV seed부터 만들고, `collector.py`에서
  체크포인트 증분 수집을 구현한다.
- 배포: `DEPLOY_ENABLED=false`로 고정돼 있다. 서버, Discord 토큰, Codex 로그인 없이 개발 중이다.
  배포 당일에 `docs/DEPLOY.md` 순서대로 한 번에 켠다. 그 전에는 `true`로 바꾸지 않는다.

## 개발 환경 메모 (Windows 개발 PC)

- 이 PC는 Windows 애플리케이션 제어 정책이 venv의 `python.exe` 런처를 막아 `uv run`이 실패한다.
  `uv sync --all-groups --frozen`으로 설치한 뒤 아래처럼 같은 검증을 실행했다.
  ```bash
  .venv/Scripts/ruff.exe check . && .venv/Scripts/ruff.exe format --check .
  PYTHONPATH="src;.venv/Lib/site-packages" <uv가 설치한 python.exe> -m pytest
  ```
  CI(ubuntu)는 원래대로 `uv run`을 쓴다.
- Docker가 없다. Docker 빌드와 컨테이너 동작은 확인하지 못했다 (CHECKLIST 참고).
- `tests/test_deploy_script.py`는 Git Bash로 `deploy/deploy.sh`를 가짜 docker와 함께 실행한다.

## 작업 기록

### 사전 수정 (a)(b)(c)

- (a) `guild.py`: 역할 기본 권한 + @everyone/역할 overwrite로 실효 권한을 계산한다. 출력 채널을
  학생회 역할 없이 볼 수 있을 가능성이 있으면 소스는 모든 멤버에게 보여야 하고, 아니면 학생회 역할을
  가진 모든 멤버가 볼 수 있어야 한다. 카테고리 overwrite 상속 처리를 뺐다. 회귀 테스트 포함.
- (b) `docs/PLAN.md`: 검토 대상을 `proposals` 테이블로 옮기는 확정 사항과 결정 기록. 구현은 T4, T5.
- (c) `bongpal.health` heartbeat + Docker HEALTHCHECK, `deploy.sh`가 healthy 후 45초 안정성 관찰,
  CI concurrency group, 서버 flock, 문서만 변경 판단을 서버의 마지막 성공 배포 기준으로 이동,
  `bongpal.dbtool`로 무결성 검사 후 복구하고 남은 WAL/SHM 삭제.
- 실행한 검증: ruff check, ruff format --check, pytest 44개 통과 (로컬). Actions 결과는 push 후 확인.
- 확인 못 함: 실제 Docker HEALTHCHECK, 실제 배포/롤백 (CHECKLIST에 등록).
