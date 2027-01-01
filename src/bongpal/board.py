"""출력 채널의 카드와 목록을 DB와 맞춘다.

- 채널 메시지를 고치는 곳은 여기뿐이다. 한 번에 하나씩(`lock`) 하고, 고치는 순간의 DB로 모양을
  만들기 때문에 여러 사람이 동시에 눌러도 마지막 모양은 항상 DB와 같다.
- 메시지를 올린 직후 번호를 적기 전에 봇이 죽어도 두 번 올리지 않는다. `sync`가 채널에 있는 봇
  메시지를 먼저 읽어, 카드에 달린 custom_id로 어느 일정의 카드인지 알아내고 이어서 쓴다.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from bongpal import cards, items
from bongpal.cards import View
from bongpal.db import transaction
from bongpal.ui import Reply, Select, UserSelect

logger = logging.getLogger("bongpal.board")

INDEX_ID = "index_message_id"
INDEX_HASH = "index_rendered"


@dataclass
class SyncStats:
    posted: int = 0
    edited: int = 0
    deleted: int = 0


def fingerprint(reply: Reply) -> str:
    parts = [reply.text, [e.to_dict() for e in reply.embeds]]
    for row in reply.rows:
        parts.append(row if isinstance(row, Select | UserSelect) else [repr(b) for b in row])
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()


class Board:
    def __init__(self, conn: sqlite3.Connection, port, view: Callable[[], View]) -> None:
        self.conn = conn
        self.port = port  # send / edit / delete / own_messages
        self.view = view  # 지금 시각과 출력 채널. 준비 전이면 channel_id가 비어 있다
        self.lock = asyncio.Lock()
        self._dirty: set[int] = set()
        self._worker: asyncio.Task | None = None

    # --- DB 기록 ----------------------------------------------------------------

    def _meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set_index(self, message_id: str | None, rendered: str = "") -> None:
        with transaction(self.conn):
            for key, value in ((INDEX_ID, message_id or ""), (INDEX_HASH, rendered)):
                self.conn.execute(
                    "INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)", (key, value)
                )

    def _saved(self) -> dict[int, tuple[str, str]]:
        return {
            r["item_id"]: (r["message_id"], r["rendered"])
            for r in self.conn.execute("SELECT * FROM cards")
        }

    def _save(self, item_id: int, message_id: str, rendered: str = "") -> None:
        with transaction(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO cards (item_id, message_id, rendered) VALUES (?, ?, ?)",
                (item_id, message_id, rendered),
            )

    def _forget(self, item_id: int) -> None:
        with transaction(self.conn):
            self.conn.execute("DELETE FROM cards WHERE item_id = ?", (item_id,))

    # --- 메시지 하나 ------------------------------------------------------------

    async def _card(self, item_id: int, stats: SyncStats) -> None:
        v = self.view()
        item = items.get(self.conn, item_id)
        saved = self._saved().get(item_id)
        if item is None or item.hidden:
            if saved:
                await self.port.delete(v.channel_id, saved[0])
                self._forget(item_id)
                stats.deleted += 1
            return
        reply = cards.card(v, item)
        rendered = fingerprint(reply)
        if saved:
            if saved[1] == rendered:
                return
            if await self.port.edit(v.channel_id, saved[0], reply):
                self._save(item_id, saved[0], rendered)
                stats.edited += 1
                return
            self._forget(item_id)  # 누가 카드를 지웠다
        if item.is_open:
            message_id = await self.port.send(v.channel_id, reply)
            self._save(item_id, message_id, rendered)
            stats.posted += 1

    async def _index(self, stats: SyncStats) -> None:
        v = self.view()
        reply = cards.index(v)
        rendered = fingerprint(reply)
        message_id = self._meta(INDEX_ID)
        if message_id:
            if self._meta(INDEX_HASH) == rendered:
                return
            if await self.port.edit(v.channel_id, message_id, reply):
                self._set_index(message_id, rendered)
                stats.edited += 1
                return
        self._set_index(await self.port.send(v.channel_id, reply), rendered)
        stats.posted += 1

    # --- 전체 맞추기 ------------------------------------------------------------

    async def _adopt(self, stats: SyncStats) -> None:
        """채널에 실제로 있는 메시지에 기록을 맞춘다. 예전 브리핑과 겹친 카드는 지운다."""
        v = self.view()
        found: dict[int, list[str]] = {}
        indexes: list[str] = []
        doomed: list[str] = []
        for m in sorted(await self.port.own_messages(v.channel_id), key=lambda m: int(m.id)):
            kind, item_id = cards.identify(m)
            if kind == "card":
                found.setdefault(item_id, []).append(m.id)
            elif kind == "index":
                indexes.append(m.id)
            elif kind == "old":
                doomed.append(m.id)

        saved = self._saved()
        for item_id in saved.keys() - found.keys():
            self._forget(item_id)
        for item_id, ids in found.items():
            keep = saved[item_id][0] if item_id in saved and saved[item_id][0] in ids else ids[0]
            doomed += [i for i in ids if i != keep]
            if items.get(self.conn, item_id, any_channel=True) is None:
                doomed.append(keep)
            elif item_id not in saved or saved[item_id][0] != keep:
                self._save(item_id, keep)
        index = self._meta(INDEX_ID)
        if index not in indexes:
            index = indexes[0] if indexes else None
            self._set_index(index)
        doomed += [i for i in indexes if i != index]
        for message_id in doomed:
            await self.port.delete(v.channel_id, message_id)
            stats.deleted += 1

    async def sync(self) -> SyncStats:
        stats = SyncStats()
        async with self.lock:
            await self._adopt(stats)
            if not self._meta(INDEX_ID):
                await self._index(stats)  # 목록이 카드보다 위에 오도록 먼저 올린다
            wanted = [i.id for i in items.list_items(self.conn)]  # 날짜순
            rest = sorted(self._saved().keys() - set(wanted))
            for item_id in [*wanted, *rest]:
                await self._card(item_id, stats)
            await self._index(stats)
        logger.info(
            "카드 맞춤: 올림 %d, 고침 %d, 지움 %d", stats.posted, stats.edited, stats.deleted
        )
        return stats

    async def update(self, item_ids: set[int]) -> None:
        """누른 일정의 카드와 목록만 고친다."""
        stats = SyncStats()
        async with self.lock:
            for item_id in sorted(item_ids):
                await self._card(item_id, stats)
            await self._index(stats)

    def request(self, item_ids: set[int]) -> asyncio.Task | None:
        """응답을 늦추지 않게 뒤에서 고친다. 그사이 더 들어온 것은 모아서 한 번에 처리한다."""
        self._dirty |= item_ids
        if not self._dirty or not self.view().channel_id:
            return None
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._drain())
        return self._worker

    async def _drain(self) -> None:
        while self._dirty:
            batch, self._dirty = self._dirty, set()
            try:
                await self.update(batch)
            except Exception:
                # 다음 정기 실행의 sync가 다시 맞춘다.
                logger.exception("카드 갱신 실패")
