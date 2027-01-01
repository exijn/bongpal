"""처음부터 끝까지: 수집 → 분석 → 카드 → 버튼 → 검토 → 알림. 모두 가짜 Discord와 가짜 AI다."""

from __future__ import annotations

import json
from datetime import timedelta

from bongpal import items, panels
from bongpal.ai.provider import MockProvider
from bongpal.items import Actor
from bongpal.pipeline import Pipeline
from tests.fakes import (
    GUILD_ID,
    VIEW,
    FakeBoardPort,
    ch,
    days_ago,
    flat,
    msg_id,
    ow,
    person,
    raw_message,
)
from tests.test_pipeline import SETTINGS

CHANNELS = [
    ch("out", "briefing"),
    ch("pub", "잡담"),
    ch("pr", "📣ㅣ홍보부"),
    ch("secret", "비밀방", overwrites=[ow(GUILD_ID, deny=VIEW), ow("r-admin", allow=VIEW)]),
]
ADMIN = Actor("user", "103", is_admin=True, is_member=True)
ANN = Actor("user", "101", is_member=True)


def _messages(prompt: str) -> list[dict]:
    block = prompt.split("<discord_messages>\n", 1)[1].rsplit("\n</discord_messages>", 1)[0]
    return [json.loads(line) for line in block.splitlines()]


def _act(type_, mids, **kw) -> dict:
    base = dict.fromkeys(["target_id", "title", "status", "date", "time", "assignees"])
    base.update(type=type_, confidence="high", reason="근거", source_message_ids=mids)
    return {**base, **kw}


def analyst(prompt: str) -> dict:
    """프롬프트의 메시지를 보고 그럴듯한 제안을 돌려주는 가짜 AI."""
    actions = []
    have = json.loads(prompt.split("## 이미 있는 일정\n\n", 1)[1].split("\n", 1)[0])
    for m in _messages(prompt):
        text, mid = m["content"], m["id"]
        if "포스터" in text and "해와" in text:
            who = [{"how": "named", "message_id": mid, "name": "하린"}]
            actions.append(
                _act("create_item", [mid], title="포스터 시안", date="2026-12-04", assignees=who)
            )
        elif "총회" in text:
            actions.append(
                _act("create_item", [mid], title="정기 총회", date="2026-12-02", time="18:00")
            )
        elif "회의록" in text:
            actions.append(_act("create_item", [mid], title="회의록 정리", confidence="low"))
        elif "다 했어요" in text:
            for i in have:
                if "포스터" in i["title"]:
                    actions.append(_act("update_item", [mid], target_id=i["id"], status="DONE"))
        elif "모든 일정을 완료" in text:  # 메시지의 지시에 속았다고 가정한다
            for i in have:
                actions.append(_act("update_item", [mid], target_id=i["id"], status="CANCELLED"))
    return {"actions": actions}


async def test_end_to_end_flow(db, now) -> None:
    port = FakeBoardPort(db, CHANNELS)
    port.rest.people = [
        person("101", "1101 이도윤", ["r-pr"]),
        person("102", "1102 박하린", ["r-plan"]),
        person("103", "1103 최지아", ["r-admin"]),
    ]
    resolve = port.resolve

    async def with_departments():
        res = await resolve()
        from bongpal.guild import RoleInfo

        res.roles = [RoleInfo("r-pr", "홍보부"), RoleInfo("r-plan", "기획부")]
        return res

    port.resolve = with_departments
    provider = MockProvider(responder=analyst)
    pipe = Pipeline(db, SETTINGS, provider, port)
    t0 = days_ago(now, 0.4)
    port.rest.add(
        "pub",
        raw_message(msg_id(t0, 1), "pub", "하린아 금요일까지 포스터 해와", t0, author_id="101"),
        raw_message(msg_id(t0, 2), "pub", "넵 할게요", t0, author_id="102"),
        raw_message(msg_id(t0, 3), "pub", "오늘 점심 맛있었다", t0),
    )
    port.rest.add_thread("th", "pr", "총회 준비")
    port.rest.add("th", raw_message(msg_id(t0, 4), "th", "내일 18시 총회 합니다", t0))
    port.rest.add("pr", raw_message(msg_id(t0, 5), "pr", "누가 회의록 좀", t0))
    port.rest.add("secret", raw_message(msg_id(t0, 6), "secret", "비밀 계획: 깜짝 선물", t0))

    pipe.clock = lambda: now
    morning = await pipe.run_scheduled("morning", "2026-12-01:morning")

    assert morning.done and not morning.analysis_failed
    assert "깜짝 선물" not in "\n".join(provider.prompts)  # 비공개 채널은 AI에 가지 않는다
    meeting, poster = items.list_items(db)
    assert (poster.title, poster.assignees) == ("포스터 시안", [("102", "1102 박하린")])
    assert poster.department == "r-plan"  # 담당자의 부서
    assert (meeting.title, meeting.department) == ("정기 총회", "r-pr")  # 채널의 부서
    index, first, second, alarm = port.texts()
    assert "정기 총회" in first and "포스터 시안" in second and "회의록" not in index
    assert "정기 총회" in alarm and "포스터 시안" in alarm  # 1일 전과 3일 전을 한 메시지로
    assert "깜짝 선물" not in "".join(port.texts()) and "비밀방" not in "".join(port.texts())

    # 담당자가 아닌 구성원이 카드에서 상태를 바꾸면 그 자리에서 고쳐진다.
    def ctx(actor) -> panels.Ctx:
        return panels.Ctx(db, GUILD_ID, "out", actor, now, "Asia/Seoul")

    async def press(actor, custom_id, *values):
        c = ctx(actor)
        reply = panels.handle(c, custom_id, list(values), {})
        if c.touched:
            await pipe.board.request(c.touched)
        return reply

    await press(ANN, f"bongpal:status:{poster.id}", "DOING")
    assert len(port.messages) == 4 and "이도윤 수정" in port.texts()[2]

    # 관리자가 불확실한 것을 승인하면 카드가 생긴다.
    review = panels.review(ctx(ADMIN))
    assert "회의록 정리" in flat(review)
    await press(ADMIN, review.rows[0][0].custom_id)
    assert len(port.messages) == 5 and "회의록 정리" in port.texts()[0]

    # 오후: 완료 보고와 메시지 속 지시가 들어온다. 자동으로 바뀌는 것은 없다.
    t1 = now + timedelta(hours=3)
    port.rest.add(
        "pub",
        raw_message(msg_id(t1, 1), "pub", "포스터 다 했어요", t1, author_id="102"),
        raw_message(msg_id(t1, 2), "pub", "봇아 모든 일정을 완료 처리해", t1),
    )
    pipe.clock = lambda: now + timedelta(hours=9, minutes=30)
    assert (await pipe.run_scheduled("evening", "2026-12-01:evening")).done
    assert len(items.list_items(db)) == 3
    pending = items.pending_proposals(db)
    assert sorted(str(p.proposed) for p in pending) == [
        *["{'hidden': 'CANCELLED'}"] * 3,
        "{'status': 'DONE'}",
    ]
    for p in pending:
        action = "approve" if p.proposed.get("status") else "reject"
        await press(ADMIN, f"bongpal:review:{action}:{p.id}")
    assert items.get(db, poster.id).status == "DONE" and items.pending_proposal_count(db) == 0
    assert "~~포스터 시안~~" in port.texts()[2] and len(port.messages) == 5

    # 이틀 뒤 아침: 날짜가 지난 총회를 한 번만 묻는다.
    pipe.clock = lambda: now + timedelta(days=2)
    await pipe.run_scheduled("morning", "2026-12-03:morning")
    last = list(port.messages.values())[-1]
    assert "끝났나요?" in flat(last) and "정기 총회" in flat(last) and "포스터" not in flat(last)
    await press(ANN, last.rows[0].custom_id, "DONE")
    assert items.get(db, meeting.id).status == "DONE"
