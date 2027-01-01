"""T3 메시지 수집 테스트. 가짜 Discord REST만 쓴다."""

from __future__ import annotations

from datetime import timedelta

from bongpal import collector
from bongpal.guild import ChannelInfo, channel_from_json
from tests.fakes import (
    BOT_ID,
    GUILD_ID,
    VIEW,
    FakeRest,
    ch,
    days_ago,
    msg_id,
    ow,
    raw_message,
    resolution,
)

OUT = ch("out", "briefing")
PUB = ch("pub", "잡담")
NOTICE = ch("notice", "알림", 5)
FORUM = ch("forum", "질문", 15)


async def _collect(db, rest, res, now, **kw):
    params = {"backfill_days": 14, "rescan_days": 7, "retention_days": 30}
    params.update(kw)
    return await collector.collect(db, rest, res, bot_user_id=BOT_ID, now=now, **params)


def _contents(db, source_id=None):
    sql = "SELECT id, content FROM messages"
    args = ()
    if source_id:
        sql += " WHERE source_id = ?"
        args = (source_id,)
    return {r["id"]: r["content"] for r in db.execute(sql + " ORDER BY id", args)}


def _checkpoint(db, source_id):
    return db.execute("SELECT checkpoint_id FROM sources WHERE id = ?", (source_id,)).fetchone()[0]


async def test_collects_text_announcement_threads_and_forum_posts(db, now) -> None:
    rest = FakeRest()
    rest.add("pub", raw_message(msg_id(days_ago(now, 1)), "pub", "회의는 금요일", days_ago(now, 1)))
    rest.add("notice", raw_message(msg_id(days_ago(now, 2)), "notice", "공지", days_ago(now, 2)))
    rest.add_thread("th1", "pub", "회의 준비")
    rest.add("th1", raw_message(msg_id(days_ago(now, 1), 5), "th1", "자료 정리", days_ago(now, 1)))
    rest.add_thread("post1", "forum", "질문글", archived=True)
    rest.add("post1", raw_message(msg_id(days_ago(now, 3)), "post1", "질문", days_ago(now, 3)))
    rest.add("out", raw_message(msg_id(days_ago(now, 1), 9), "out", "브리핑", days_ago(now, 1)))

    stats = await _collect(db, rest, resolution([OUT, PUB, NOTICE, FORUM]), now)

    assert stats.errors == []
    assert sorted(_contents(db).values()) == sorted(["회의는 금요일", "공지", "자료 정리", "질문"])
    assert "out" not in rest.calls  # 출력 채널은 아예 조회하지 않는다


async def test_backfill_starts_at_initial_backfill_days(db, now) -> None:
    rest = FakeRest()
    old = days_ago(now, 20)
    recent = days_ago(now, 10)
    rest.add("pub", raw_message(msg_id(old), "pub", "오래됨", old))
    rest.add("pub", raw_message(msg_id(recent), "pub", "최근", recent))

    await _collect(db, rest, resolution([OUT, PUB]), now)

    assert list(_contents(db).values()) == ["최근"]


async def test_collecting_twice_creates_no_duplicates(db, now) -> None:
    rest = FakeRest()
    for i in range(250):
        at = days_ago(now, 5) + timedelta(minutes=i)
        rest.add("pub", raw_message(msg_id(at), "pub", f"m{i}", at))
    res = resolution([OUT, PUB])

    first = await _collect(db, rest, res, now)
    second = await _collect(db, rest, res, now)

    assert first.stored == 250
    assert second.stored == 0
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 250


async def test_failure_mid_collection_does_not_move_checkpoint_past_saved_page(db, now) -> None:
    rest = FakeRest()
    ids = []
    for i in range(250):
        at = days_ago(now, 5) + timedelta(minutes=i)
        ids.append(msg_id(at))
        rest.add("pub", raw_message(ids[-1], "pub", f"m{i}", at))
    rest.fail_after_calls["pub"] = 1  # 첫 페이지만 성공
    res = resolution([OUT, PUB])

    stats = await _collect(db, rest, res, now)

    assert any("pub" in e for e in stats.errors)
    assert _checkpoint(db, "pub") == ids[99]
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 100

    # 다음 실행은 저장된 지점에서 이어서 빠짐없이 가져온다.
    rest.fail_after_calls.clear()
    await _collect(db, rest, res, now)
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 250
    assert _checkpoint(db, "pub") == ids[-1]


async def test_bot_own_messages_and_system_messages_are_skipped(db, now) -> None:
    rest = FakeRest()
    at = days_ago(now, 1)
    rest.add(
        "pub",
        raw_message(msg_id(at, 1), "pub", "봇 메시지", at, author_id=BOT_ID),
        raw_message(msg_id(at, 2), "pub", "입장", at, type_=7),
        raw_message(msg_id(at, 3), "pub", "사람", at),
    )
    await _collect(db, rest, resolution([OUT, PUB]), now)
    assert list(_contents(db).values()) == ["사람"]
    assert _checkpoint(db, "pub") == msg_id(at, 3)


async def test_rescan_detects_edits_and_deletions(db, now) -> None:
    rest = FakeRest()
    a, b = days_ago(now, 2), days_ago(now, 1)
    rest.add(
        "pub", raw_message(msg_id(a), "pub", "원래", a), raw_message(msg_id(b), "pub", "삭제될", b)
    )
    res = resolution([OUT, PUB])
    await _collect(db, rest, res, now)

    rest.messages["pub"] = [raw_message(msg_id(a), "pub", "수정됨", a, edited=now)]
    stats = await _collect(db, rest, res, now)

    assert stats.edited == 1
    assert stats.deleted == 1
    assert _contents(db) == {msg_id(a): "수정됨", msg_id(b): None}


async def test_api_failure_during_rescan_is_not_treated_as_deletion(db, now) -> None:
    rest = FakeRest()
    at = days_ago(now, 1)
    rest.add("pub", raw_message(msg_id(at), "pub", "남아야 함", at))
    res = resolution([OUT, PUB])
    await _collect(db, rest, res, now)

    rest.fail_channels.add("pub")
    stats = await _collect(db, rest, res, now)

    assert stats.deleted == 0
    assert stats.errors
    assert _contents(db) == {msg_id(at): "남아야 함"}


async def test_rescan_only_considers_window(db, now) -> None:
    """재조회 창(7일)보다 오래된 메시지는 응답에 없더라도 삭제로 보지 않는다."""
    rest = FakeRest()
    old = days_ago(now, 10)
    rest.add("pub", raw_message(msg_id(old), "pub", "오래됨", old))
    res = resolution([OUT, PUB])
    await _collect(db, rest, res, now)
    rest.messages["pub"] = []
    stats = await _collect(db, rest, res, now)
    assert stats.deleted == 0
    assert _contents(db) == {msg_id(old): "오래됨"}


async def test_retention_purges_body_but_keeps_metadata(db, now) -> None:
    rest = FakeRest()
    at = days_ago(now, 5)
    rest.add("pub", raw_message(msg_id(at), "pub", "본문", at))
    res = resolution([OUT, PUB])
    await _collect(db, rest, res, now)

    later = now + timedelta(days=26)
    stats = await _collect(db, rest, res, later)

    assert stats.purged_retention == 1
    row = db.execute("SELECT * FROM messages").fetchone()
    assert row["content"] is None and row["purged_reason"] == "RETENTION"
    assert row["id"] == msg_id(at) and row["created_at"]


async def test_channel_becoming_private_stops_collection_and_purges_bodies(db, now) -> None:
    rest = FakeRest()
    at = days_ago(now, 1)
    rest.add("pub", raw_message(msg_id(at), "pub", "비밀이 될 내용", at))
    rest.add_thread("th1", "pub", "스레드")
    rest.add("th1", raw_message(msg_id(at, 1), "th1", "스레드 내용", at))
    await _collect(db, rest, resolution([OUT, PUB]), now)
    assert len(_contents(db)) == 2

    private = ch("pub", "잡담", overwrites=[ow(GUILD_ID, deny=VIEW)])
    rest.add("pub", raw_message(msg_id(now, 1), "pub", "새 비밀", now))
    rest.calls.clear()
    stats = await _collect(db, rest, resolution([OUT, private]), now + timedelta(hours=1))

    assert stats.newly_excluded == [("pub", "VISIBILITY")]
    assert set(_contents(db).values()) == {None}
    assert "pub" not in rest.calls and "th1" not in rest.calls
    states = {r["id"]: r["state"] for r in db.execute("SELECT id, state FROM sources")}
    assert states == {"pub": "EXCLUDED", "th1": "EXCLUDED"}
    assert collector.pending_messages(db) == []


async def test_exclude_now_during_collection_stops_before_next_page(db, now) -> None:
    rest = FakeRest()
    for i in range(250):
        at = days_ago(now, 5) + timedelta(minutes=i)
        rest.add("pub", raw_message(msg_id(at), "pub", f"m{i}", at))

    def exclude_after_first(channel_id):
        if rest.calls[channel_id] == 1:
            collector.exclude_now(db, "pub", "COMMAND", now)

    rest.on_fetch = exclude_after_first
    await _collect(db, rest, resolution([OUT, PUB]), now)

    assert rest.calls["pub"] == 1
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


async def test_deleted_channel_is_purged(db, now) -> None:
    rest = FakeRest()
    at = days_ago(now, 1)
    rest.add("pub", raw_message(msg_id(at), "pub", "내용", at))
    await _collect(db, rest, resolution([OUT, PUB]), now)
    stats = await _collect(db, rest, resolution([OUT]), now)
    assert stats.newly_excluded == [("pub", "GONE")]
    assert _contents(db) == {msg_id(at): None}


async def test_unresolved_config_collects_nothing(db, now) -> None:
    rest = FakeRest()
    rest.add("pub", raw_message(msg_id(days_ago(now, 1)), "pub", "x", days_ago(now, 1)))
    stats = await _collect(db, rest, resolution([PUB]), now)  # 출력 채널 없음
    assert stats.errors and rest.calls == {}


async def test_new_channels_are_listed_for_status(db, now) -> None:
    rest = FakeRest()
    await _collect(db, rest, resolution([OUT, PUB]), now - timedelta(days=10))
    await _collect(db, rest, resolution([OUT, PUB, NOTICE]), now)
    assert collector.new_sources(db, now - timedelta(days=7)) == [NOTICE["name"]]


def test_ai_budget_allows_extra_calls_only_on_that_day(db) -> None:
    collector.record_ai_call(db, "2026-12-01")
    assert collector.ai_budget(db, "2026-12-01", 1) == 0
    db.execute("INSERT INTO app_meta (key, value) VALUES ('ai_extra:2026-12-01', '2')")
    db.commit()
    assert collector.ai_budget(db, "2026-12-01", 1) == 2
    assert collector.ai_budget(db, "2026-12-02", 1) == 1


def test_env_exclusions_are_seeded_only_once(db, now) -> None:
    channels = [
        channel_from_json(ch("cat", "동아리방", 4)),
        ChannelInfo(id="pub", name="잡담", type="text"),
    ]
    assert collector.seed_exclusions(db, ["동아리"], channels, now) == []
    assert collector.excluded_ids(db) == {"cat"}

    # .env를 바꿔도 다시 덮어쓰지 않는다.
    assert collector.seed_exclusions(db, ["잡담"], channels, now) == []
    assert collector.excluded_ids(db) == {"cat"}


def test_env_seed_with_missing_name_refuses_and_retries_later(db, now) -> None:
    channels = [ChannelInfo(id="pub", name="잡담", type="text")]
    assert collector.seed_exclusions(db, ["없는채널"], channels, now) == ["없는채널"]
    assert collector.excluded_ids(db) == set()
    assert collector.seed_exclusions(db, ["잡담"], channels, now) == []
    assert collector.excluded_ids(db) == {"pub"}


async def test_realtime_edit_and_delete(db, now) -> None:
    rest = FakeRest()
    at = days_ago(now, 1)
    rest.add(
        "pub",
        raw_message(msg_id(at), "pub", "원래", at),
        raw_message(msg_id(at, 1), "pub", "b", at),
    )
    await _collect(db, rest, resolution([OUT, PUB]), now)

    assert collector.apply_realtime_edit(db, msg_id(at), "고침", now)
    assert collector.apply_realtime_delete(db, [msg_id(at, 1), "unknown"], now) == 1
    assert not collector.apply_realtime_edit(db, msg_id(at, 1), "되살리기", now)
    assert _contents(db) == {msg_id(at): "고침", msg_id(at, 1): None}


async def test_multi_day_backfill_analysis_does_not_skip_messages(db, now) -> None:
    """AI 호출 한도가 하루 2회, 한 번에 50개씩이면 230개는 3일에 걸쳐 빠짐없이 분석된다."""
    rest = FakeRest()
    all_ids = []
    for i in range(230):
        at = days_ago(now, 13) + timedelta(minutes=i)
        all_ids.append(msg_id(at))
        rest.add("pub", raw_message(all_ids[-1], "pub", f"m{i}", at))
    await _collect(db, rest, resolution([OUT, PUB]), now)

    analyzed: list[str] = []
    for day_index in range(5):
        day = f"2026-12-{day_index + 1:02d}"
        while collector.ai_calls_on(db, day) < 2:
            batch = collector.pending_messages(db, limit=50)
            if not batch:
                break
            collector.record_ai_call(db, day)
            ids = [r["id"] for r in batch]
            analyzed.extend(ids)
            collector.mark_analyzed(db, ids, now)
        if day_index == 0:
            assert len(analyzed) == 100

    assert analyzed == all_ids  # 순서대로, 중복도 누락도 없이
    assert collector.pending_messages(db) == []
