"""Unit tests for scripts/sandbox_preflight.py real admin & forum topic permission checks."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.error import Forbidden

from scripts.sandbox_preflight import probe_bot_permissions


def _make_fake_bot(
    *,
    chat_type: str = "supergroup",
    is_forum: bool = True,
    member_status: str = "administrator",
    can_manage_topics: bool = True,
    can_delete_messages: bool = True,
    can_send_messages: bool | None = None,
    create_topic_error: Exception | None = None,
):
    me = SimpleNamespace(id=111111, username="sandbox_test_bot")
    chat = SimpleNamespace(id=-1001000000001, title="SandboxForum", type=chat_type, is_forum=is_forum)
    member = SimpleNamespace(
        status=member_status,
        can_manage_topics=can_manage_topics,
        can_delete_messages=can_delete_messages,
        can_send_messages=can_send_messages,
        can_post_messages=None,
    )
    bot = SimpleNamespace(
        initialize=AsyncMock(),
        shutdown=AsyncMock(),
        get_me=AsyncMock(return_value=me),
        get_chat=AsyncMock(return_value=chat),
        get_chat_member=AsyncMock(return_value=member),
        create_forum_topic=(
            AsyncMock(side_effect=create_topic_error)
            if create_topic_error
            else AsyncMock(return_value=SimpleNamespace(message_thread_id=888))
        ),
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=999)),
        delete_message=AsyncMock(),
        delete_forum_topic=AsyncMock(),
    )
    return bot


class TestSandboxPreflightPermissions(unittest.TestCase):
    def test_pass_when_all_forum_and_admin_permissions_present(self) -> None:
        async def _run() -> None:
            bot = _make_fake_bot()
            res = await probe_bot_permissions(
                bot_id="bot1",
                token="111:TEST",
                admin_group_id=-1001000000001,
                active_write_test=False,
                bot_factory=lambda _t: bot,
            )
            self.assertTrue(res.ok)
            self.assertTrue(res.is_forum)
            self.assertTrue(res.can_manage_topics)
            self.assertTrue(res.can_delete_messages)
            self.assertTrue(res.can_send_messages)
            self.assertIn("PASS", res.format_line())

        asyncio.run(_run())

    def test_fail_when_group_is_not_forum(self) -> None:
        async def _run() -> None:
            bot = _make_fake_bot(is_forum=False)
            res = await probe_bot_permissions(
                bot_id="bot1",
                token="111:TEST",
                admin_group_id=-1001000000001,
                bot_factory=lambda _t: bot,
            )
            self.assertFalse(res.ok)
            self.assertTrue(any("is_forum=False" in e for e in res.errors))

        asyncio.run(_run())

    def test_fail_when_bot_is_regular_member_not_admin(self) -> None:
        async def _run() -> None:
            bot = _make_fake_bot(member_status="member")
            res = await probe_bot_permissions(
                bot_id="bot2",
                token="222:TEST",
                admin_group_id=-1001000000002,
                bot_factory=lambda _t: bot,
            )
            self.assertFalse(res.ok)
            self.assertTrue(any("不是群组管理员" in e for e in res.errors))

        asyncio.run(_run())

    def test_fail_when_admin_missing_can_manage_topics_or_can_delete_messages(self) -> None:
        async def _run() -> None:
            bot = _make_fake_bot(can_manage_topics=False, can_delete_messages=False)
            res = await probe_bot_permissions(
                bot_id="bot3",
                token="333:TEST",
                admin_group_id=-1001000000003,
                bot_factory=lambda _t: bot,
            )
            self.assertFalse(res.ok)
            self.assertTrue(any("can_manage_topics=False" in e for e in res.errors))
            self.assertTrue(any("can_delete_messages=False" in e for e in res.errors))

        asyncio.run(_run())

    def test_active_write_probe_verifies_create_topic_send_and_cleanup(self) -> None:
        async def _run() -> None:
            bot_ok = _make_fake_bot()
            res_ok = await probe_bot_permissions(
                bot_id="bot1",
                token="111:TEST",
                admin_group_id=-1001000000001,
                active_write_test=True,
                bot_factory=lambda _t: bot_ok,
            )
            self.assertTrue(res_ok.ok)
            self.assertTrue(res_ok.active_write_verified)
            bot_ok.create_forum_topic.assert_awaited_once()
            bot_ok.send_message.assert_awaited_once()
            bot_ok.delete_message.assert_awaited_once()
            bot_ok.delete_forum_topic.assert_awaited_once_with(-1001000000001, 888)

            bot_denied = _make_fake_bot(create_topic_error=Forbidden("Not enough rights to create a topic"))
            res_fail = await probe_bot_permissions(
                bot_id="bot1",
                token="111:TEST",
                admin_group_id=-1001000000001,
                active_write_test=True,
                bot_factory=lambda _t: bot_denied,
            )
            self.assertFalse(res_fail.ok)
            self.assertFalse(res_fail.active_write_verified)
            self.assertTrue(any("实测创建话题/发消息失败" in e for e in res_fail.errors))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
