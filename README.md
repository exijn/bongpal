# 박봉팔 (Bongpal)

학생회 Discord 대화에서 업무와 일정을 추출해 추적하고, 하루 두 번 브리핑하는 봇.

- 규칙: [AGENTS.md](./AGENTS.md)
- 계획: [docs/PLAN.md](./docs/PLAN.md)
- 배포: [docs/DEPLOY.md](./docs/DEPLOY.md)

## 개발

```bash
uv sync --all-groups
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

설정, 실행, 백업/복구, 문제 해결은 작업이 진행되며 이 섹션에 채워진다 (T11에서 완성).
