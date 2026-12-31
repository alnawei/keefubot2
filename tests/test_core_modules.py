"""Batch 3 independent module tests and legacy behavioral parity checks for kf_bots.core."""

from __future__ import annotations

import asyncio
import pickle
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut
from telegram.ext import ApplicationBuilder, PicklePersistence

from kf_bots.bots.base import BaseBotPlugin, NullBotPlugin
from kf_bots.common.config_loader import load_system_config
from kf_bots.common.config_schema import BotInstanceConfig
from kf_bots.core import (
    AdminCommandService,
    BotRuntime,
    CoreErrorHandler,
    ForumService,
    MediaGroupService,
    RelayService,
    register_core_handlers,
)
from kf_bots.database import DatabaseManager, TicketRepository
from kf_bots.filters import GlobalFilterEngine, GlobalFilterStateStore
from kf_bots.queue import DurableUpdateQueue

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeJob:
    def __init__(self, name: str, callback, chat_id: int | None, data, queue: "_FakeJobQueue"):
        self.name = name
        self.callback = callback
        self.chat_id = chat_id
        self.data = data
        self._queue = queue
        self.removed = False

    def schedule_removal(self) -> None:
        self.removed = True
        self._queue.jobs = [j for j in self._queue.jobs if j is not self]


class _FakeJobQueue:
    def __init__(self) -> None:
        self.jobs: list[_FakeJob] = []

    def run_once(self, callback, when, chat_id=None, name=None, data=None):
        job = _FakeJob(name or "", callback, chat_id, data, self)
        self.jobs.append(job)
        return job

    def get_jobs_by_name(self, name: str) -> list[_FakeJob]:
        return [j for j in self.jobs if j.name == name and not j.removed]


class _SampleMenuPlugin(BaseBotPlugin):
    plugin_name = "sample_menu"

    def __init__(self) -> None:
        self.custom_registered = False

    def build_start_keyboard(self, runtime: BotRuntime):
        return {"keyboard": [["✈️ 代理个人版"]]}

    async def handle_private_text(self, update, context, runtime: BotRuntime) -> bool:
        if update.message.text.strip() == "✈️ 代理个人版":
            await update.message.reply_html("个人版代理详情")
            return True
        return False

    def register_custom_handlers(self, application, runtime: BotRuntime) -> None:
        self.custom_registered = True


def _make_runtime(
    tmp: Path,
    *,
    bot_id: str = "bot1",
    admin_group_id: int = -1001000000001,
    delete_topic_as_forever_ban: bool = False,
    plugin: BaseBotPlugin | None = None,
) -> tuple[BotRuntime, DatabaseManager, DurableUpdateQueue]:
    sys_cfg = load_system_config(
        project_root=PROJECT_ROOT,
        env_override={
            "BOT1_TOKEN": "111111111:AAABBBCCC_BOT1_TOKEN",
            "BOT2_TOKEN": "222222222:AAABBBCCC_BOT2_TOKEN",
            "BOT3_TOKEN": "333333333:AAABBBCCC_BOT3_TOKEN",
        },
    )
    inst = BotInstanceConfig(
        id=bot_id,
        app_name=f"interactive-{bot_id}",
        plugin=bot_id,
        enabled=True,
        token_env="BOT1_TOKEN",
        bot_token="111111111:AAABBBCCC_BOT1_TOKEN",
        admin_group_id=admin_group_id,
        admin_user_ids=(1281631753,),
        support_contact="@QS00008",
        welcome_message="欢迎测试消息",
        captcha_success_message="验证通过欢迎语",
        delete_topic_as_forever_ban=delete_topic_as_forever_ban,
        delete_user_message_on_clear_cmd=True,
        data_dir=tmp / bot_id,
    )
    db_mgr = DatabaseManager(bot_id, inst.business_db_path)
    db_mgr.init_schema()
    repo = TicketRepository(db_mgr, admin_group_id=admin_group_id)
    queue = DurableUpdateQueue(
        bot_id=bot_id,
        db_path=inst.durable_inbox_path,
        update_deserializer=lambda p, _b: p,
    )
    engine = GlobalFilterEngine(
        sys_cfg.global_filters, state_store=GlobalFilterStateStore(None)
    )
    runtime = BotRuntime(
        instance_cfg=inst,
        global_filters=sys_cfg.global_filters,
        filter_engine=engine,
        db_manager=db_mgr,
        ticket_repo=repo,
        queue=queue,
        plugin=plugin or NullBotPlugin(),
    )
    return runtime, db_mgr, queue


def _make_user(user_id: int, first_name: str = "Alice", username: str | None = "alice", is_premium: bool = False):
    return SimpleNamespace(
        id=user_id,
        first_name=first_name,
        last_name=None,
        full_name=first_name,
        username=username,
        is_premium=is_premium,
    )


def _make_message(
    *,
    chat_id: int,
    message_id: int,
    text: str | None = None,
    caption: str | None = None,
    media_group_id: str | None = None,
    message_thread_id: int | None = None,
    reply_to_message: object | None = None,
    forum_topic_created: bool = False,
    forum_topic_closed: bool = False,
    forum_topic_reopened: bool = False,
):
    return SimpleNamespace(
        id=message_id,
        message_id=message_id,
        chat=SimpleNamespace(id=chat_id),
        text=text,
        caption=caption,
        caption_html=caption,
        media_group_id=media_group_id,
        message_thread_id=message_thread_id,
        reply_to_message=reply_to_message,
        forum_topic_created=forum_topic_created,
        forum_topic_closed=forum_topic_closed,
        forum_topic_reopened=forum_topic_reopened,
        reply_html=AsyncMock(),
    )


class TestCoreErrorHandler(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_core_err_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_error_handler_reports_retryable_and_skips_non_retryable(self) -> None:
        async def _run() -> None:
            rt, db_mgr, queue = _make_runtime(self.tmp)
            self.addCleanup(db_mgr.dispose)
            self.addCleanup(queue.close)

            handler = CoreErrorHandler(rt)

            # Retryable TimedOut -> recorded in queue._failed_updates
            await handler.handle_error(
                SimpleNamespace(update_id=101),
                SimpleNamespace(error=TimedOut("network slow")),
            )
            self.assertIn(101, queue._failed_updates)

            # Retryable RetryAfter -> preserves retry_after delay
            await handler.handle_error(
                SimpleNamespace(update_id=102),
                SimpleNamespace(error=RetryAfter(12)),
            )
            self.assertEqual(queue._failed_updates[102][1], 12.0)

            # Non-retryable BadRequest & Forbidden -> NOT queued for infinite retry
            await handler.handle_error(
                SimpleNamespace(update_id=103),
                SimpleNamespace(error=BadRequest("message to delete not found")),
            )
            await handler.handle_error(
                SimpleNamespace(update_id=104),
                SimpleNamespace(error=Forbidden("bot was blocked by the user")),
            )
            self.assertNotIn(103, queue._failed_updates)
            self.assertNotIn(104, queue._failed_updates)

        asyncio.run(_run())


class TestForumService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_core_forum_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_ensure_topic_contact_card_and_topic_status_events(self) -> None:
        async def _run() -> None:
            rt, db_mgr, queue = _make_runtime(self.tmp)
            self.addCleanup(db_mgr.dispose)
            self.addCleanup(queue.close)
            forum = ForumService(rt)

            user = _make_user(5001, "Alice", "alice_tg", is_premium=True)
            rt.ticket_repo.upsert_user(user_id=5001, first_name="Alice", last_name=None, username="alice_tg")

            bot = SimpleNamespace(
                create_forum_topic=AsyncMock(return_value=SimpleNamespace(message_thread_id=701)),
                send_message=AsyncMock(),
                get_user_profile_photos=AsyncMock(return_value=SimpleNamespace(total_count=0, photos=[])),
                send_contact=AsyncMock(),
                send_photo=AsyncMock(),
            )
            ctx = SimpleNamespace(bot=bot)

            tid = await forum.ensure_user_topic(user=user, context=ctx)
            self.assertEqual(tid, 701)
            bot.create_forum_topic.assert_awaited_once()
            bot.send_contact.assert_awaited_once()

            # Second call reuses existing topic without creating a duplicate
            tid2 = await forum.ensure_user_topic(user=user, context=ctx)
            self.assertEqual(tid2, 701)
            self.assertEqual(bot.create_forum_topic.await_count, 1)

            # Close & reopen service messages
            close_upd = SimpleNamespace(
                message=_make_message(chat_id=rt.admin_group_id, message_id=1, message_thread_id=701, forum_topic_closed=True)
            )
            self.assertTrue(await forum.handle_topic_service_message(update=close_upd, user_id=5001, context=ctx))
            self.assertEqual(rt.ticket_repo.get_topic_status(701), "closed")

            reopen_upd = SimpleNamespace(
                message=_make_message(chat_id=rt.admin_group_id, message_id=2, message_thread_id=701, forum_topic_reopened=True)
            )
            self.assertTrue(await forum.handle_topic_service_message(update=reopen_upd, user_id=5001, context=ctx))
            self.assertEqual(rt.ticket_repo.get_topic_status(701), "opened")

        asyncio.run(_run())


class TestMediaGroupAndRelayService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_core_relay_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _build_relay_fixture(self, *, delete_topic_as_forever_ban: bool = False, plugin: BaseBotPlugin | None = None):
        rt, db_mgr, queue = _make_runtime(
            self.tmp,
            delete_topic_as_forever_ban=delete_topic_as_forever_ban,
            plugin=plugin or _SampleMenuPlugin(),
        )
        self.addCleanup(db_mgr.dispose)
        self.addCleanup(queue.close)
        forum = ForumService(rt)
        mg = MediaGroupService(rt, delay_seconds=5.0)
        relay = RelayService(rt, forum, mg)
        return rt, forum, mg, relay

    def test_media_group_ad_at_first_middle_or_last_blocks_entire_album_zero_sent(self) -> None:
        async def _run() -> None:
            for ad_pos in (0, 1, 2):
                rt, _forum, mg, relay = self._build_relay_fixture()
                user_id = 6000 + ad_pos
                user = _make_user(user_id, f"User{ad_pos}")
                rt.ticket_repo.upsert_user(user_id=user_id, first_name=f"User{ad_pos}", last_name=None, username=None)
                rt.ticket_repo.set_user_thread_id(user_id, 800 + ad_pos)

                admin_chat = SimpleNamespace(
                    send_copies=AsyncMock(return_value=[]),
                    send_copy=AsyncMock(),
                )
                bot = SimpleNamespace(get_chat=AsyncMock(return_value=admin_chat))
                jq = _FakeJobQueue()
                ud: dict = {"is_human": True}
                app = SimpleNamespace(user_data={user_id: ud})
                ctx = SimpleNamespace(bot=bot, job_queue=jq, user_data=ud, application=app)

                gid = f"album_e2e_{ad_pos}"
                # Send 3 photos; ad appears at first (0), middle (1), or last (2)
                for idx in range(3):
                    caption = "点击快搜百万优惠" if idx == ad_pos else None
                    msg = _make_message(
                        chat_id=user_id,
                        message_id=10 + idx,
                        caption=caption,
                        media_group_id=gid,
                    )
                    upd = SimpleNamespace(
                        effective_user=user,
                        effective_chat=SimpleNamespace(id=user_id),
                        message=msg,
                    )
                    await relay.handle_private_media(upd, ctx)

                # Delayed late 4th clean photo arrives out-of-order after ad
                late_msg = _make_message(chat_id=user_id, message_id=99, caption=None, media_group_id=gid)
                late_upd = SimpleNamespace(
                    effective_user=user,
                    effective_chat=SimpleNamespace(id=user_id),
                    message=late_msg,
                )
                await relay.handle_private_media(late_upd, ctx)

                # Execute any remaining scheduled jobs (there should be none!)
                self.assertEqual(jq.jobs, [], msg=f"Pending album job must be cancelled for ad_pos={ad_pos}")
                admin_chat.send_copies.assert_not_awaited()

        asyncio.run(_run())

    def test_clean_album_flushes_all_photos_together_and_saves_maps(self) -> None:
        async def _run() -> None:
            rt, _forum, mg, relay = self._build_relay_fixture()
            user = _make_user(6100, "CleanUser")
            rt.ticket_repo.upsert_user(user_id=6100, first_name="CleanUser", last_name=None, username=None)
            rt.ticket_repo.set_user_thread_id(6100, 810)

            admin_chat = SimpleNamespace(
                send_copies=AsyncMock(
                    return_value=[
                        SimpleNamespace(message_id=901),
                        SimpleNamespace(message_id=902),
                        SimpleNamespace(message_id=903),
                    ]
                )
            )
            bot = SimpleNamespace(get_chat=AsyncMock(return_value=admin_chat))
            jq = _FakeJobQueue()
            ud: dict = {"is_human": True}
            app = SimpleNamespace(user_data={6100: ud})
            ctx = SimpleNamespace(bot=bot, job_queue=jq, user_data=ud, application=app)

            for idx in range(3):
                msg = _make_message(
                    chat_id=6100,
                    message_id=50 + idx,
                    caption="订单截图" if idx == 0 else None,
                    media_group_id="clean_album_1",
                )
                upd = SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=6100), message=msg)
                await relay.handle_private_media(upd, ctx)

            # Exactly 1 debounced flush job should exist
            self.assertEqual(len(jq.jobs), 1)
            job = jq.jobs[0]
            await job.callback(SimpleNamespace(job=job, bot=bot, application=app))

            admin_chat.send_copies.assert_awaited_once_with(
                6100, [50, 51, 52], message_thread_id=810
            )
            self.assertEqual(rt.ticket_repo.find_group_message_id(user_id=6100, user_chat_message_id=51), 902)

        asyncio.run(_run())

    def test_relay_menu_greeting_bidirectional_quotes_and_deleted_topic(self) -> None:
        async def _run() -> None:
            rt, _forum, _mg, relay = self._build_relay_fixture(delete_topic_as_forever_ban=False)
            user = _make_user(7001, "Buyer")
            admin_user = _make_user(1281631753, "Admin")

            admin_chat = SimpleNamespace(send_copy=AsyncMock(return_value=SimpleNamespace(message_id=3001)))
            user_chat = SimpleNamespace(send_copy=AsyncMock(return_value=SimpleNamespace(message_id=4001)))

            async def _get_chat(cid: int):
                return admin_chat if cid == rt.admin_group_id else user_chat

            bot = SimpleNamespace(
                get_chat=AsyncMock(side_effect=_get_chat),
                create_forum_topic=AsyncMock(return_value=SimpleNamespace(message_thread_id=777)),
                send_message=AsyncMock(),
                get_user_profile_photos=AsyncMock(return_value=SimpleNamespace(total_count=0, photos=[])),
                send_contact=AsyncMock(),
            )
            jq = _FakeJobQueue()
            ud: dict = {"is_human": True}
            ctx = SimpleNamespace(bot=bot, job_queue=jq, user_data=ud, application=SimpleNamespace(user_data={7001: ud}))

            # 1. Business menu button -> handled by plugin, NOT forwarded, does NOT consume rate limit
            menu_msg = _make_message(chat_id=7001, message_id=1, text="✈️ 代理个人版")
            await relay.handle_private_text(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=7001), message=menu_msg),
                ctx,
            )
            menu_msg.reply_html.assert_awaited_once_with("个人版代理详情")
            admin_chat.send_copy.assert_not_awaited()

            # 2. Pure greeting -> friendly hint, NOT forwarded
            hi_msg = _make_message(chat_id=7001, message_id=2, text="你好")
            await relay.handle_private_text(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=7001), message=hi_msg),
                ctx,
            )
            self.assertIn("系统提示", hi_msg.reply_html.call_args.args[0])
            admin_chat.send_copy.assert_not_awaited()

            # 3. Business text containing greeting -> forwarded to admin group & creates topic 777
            biz_msg = _make_message(chat_id=7001, message_id=3, text="你好，请问怎么充值")
            await relay.handle_private_text(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=7001), message=biz_msg),
                ctx,
            )
            admin_chat.send_copy.assert_awaited_once_with(7001, 3, message_thread_id=777)

            # 4. Admin replies quoting message 3001 -> forwarded to user quoting original message 3
            a2u_msg = _make_message(
                chat_id=rt.admin_group_id,
                message_id=3002,
                text="请发订单号",
                message_thread_id=777,
                reply_to_message=SimpleNamespace(message_id=3001),
            )
            await relay.handle_admin_to_user(
                SimpleNamespace(
                    effective_user=admin_user,
                    effective_chat=SimpleNamespace(id=rt.admin_group_id),
                    message=a2u_msg,
                ),
                ctx,
            )
            user_chat.send_copy.assert_awaited_once_with(
                rt.admin_group_id, 3002, reply_to_message_id=3
            )

            # 5. Message from a DIFFERENT admin group is strictly ignored
            foreign_msg = _make_message(chat_id=-1009999999999, message_id=99, text="wrong group", message_thread_id=777)
            await relay.handle_admin_to_user(
                SimpleNamespace(
                    effective_user=admin_user,
                    effective_chat=SimpleNamespace(id=-1009999999999),
                    message=foreign_msg,
                ),
                ctx,
            )
            self.assertEqual(user_chat.send_copy.await_count, 1)

            # 6. Deleted topic BadRequest resets message_thread_id=0 when delete_topic_as_forever_ban=False
            ud["last_message_time"] = 0  # bypass rate limit in test
            admin_chat.send_copy = AsyncMock(side_effect=BadRequest("Message thread not found"))
            msg4 = _make_message(chat_id=7001, message_id=4, text="再发一条消息")
            await relay.handle_private_text(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=7001), message=msg4),
                ctx,
            )
            self.assertEqual(rt.ticket_repo.get_user_by_id(7001).message_thread_id, 0)
            self.assertIn("请再发送一条消息用来激活对话", msg4.reply_html.call_args.args[0])

            # 7. Retryable TimedOut propagates cleanly without replying failure spam to user
            ud["last_message_time"] = 0
            rt.ticket_repo.set_user_thread_id(7001, 777)
            admin_chat.send_copy = AsyncMock(side_effect=TimedOut("api timeout"))
            msg5 = _make_message(chat_id=7001, message_id=5, text="网络超时测试")
            with self.assertRaises(TimedOut):
                await relay.handle_private_text(
                    SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=7001), message=msg5),
                    ctx,
                )
            msg5.reply_html.assert_not_awaited()

        asyncio.run(_run())


class TestAdminCommandsAndDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_core_admin_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_clear_chunks_over_100_messages_and_broadcast_rate_limits(self) -> None:
        async def _run() -> None:
            rt, db_mgr, queue = _make_runtime(self.tmp, plugin=_SampleMenuPlugin())
            self.addCleanup(db_mgr.dispose)
            self.addCleanup(queue.close)

            admin_cmds = AdminCommandService(rt, broadcast_rate_per_sec=100.0)
            admin = _make_user(1281631753, "Boss")
            regular = _make_user(9001, "Customer")

            # Seed 250 mapped messages for user 9001 + second user 9002 for broadcast
            rt.ticket_repo.upsert_user(user_id=9001, first_name="Customer", last_name=None, username=None)
            rt.ticket_repo.set_user_thread_id(9001, 555)
            rt.ticket_repo.upsert_user(user_id=9002, first_name="Customer2", last_name=None, username=None)
            for mid in range(1, 251):
                rt.ticket_repo.save_message_map(user_id=9001, user_chat_message_id=mid, group_chat_message_id=1000 + mid)

            bot = SimpleNamespace(
                delete_forum_topic=AsyncMock(),
                delete_messages=AsyncMock(),
                get_chat=AsyncMock(return_value=SimpleNamespace(send_copy=AsyncMock())),
                send_message=AsyncMock(),
            )
            jq = _FakeJobQueue()
            ctx = SimpleNamespace(bot=bot, job_queue=jq)

            # Non-admin denied
            non_admin_msg = _make_message(chat_id=rt.admin_group_id, message_id=1, message_thread_id=555)
            await admin_cmds.handle_clear(
                SimpleNamespace(effective_user=regular, effective_chat=SimpleNamespace(id=rt.admin_group_id), message=non_admin_msg),
                ctx,
            )
            non_admin_msg.reply_html.assert_awaited_once_with("你没有权限执行此操作。")
            bot.delete_forum_topic.assert_not_awaited()

            # Admin /clear -> deletes topic & chunks 250 user messages into 100 + 100 + 50
            admin_clear_msg = _make_message(chat_id=rt.admin_group_id, message_id=2, message_thread_id=555)
            await admin_cmds.handle_clear(
                SimpleNamespace(effective_user=admin, effective_chat=SimpleNamespace(id=rt.admin_group_id), message=admin_clear_msg),
                ctx,
            )
            bot.delete_forum_topic.assert_awaited_once_with(rt.admin_group_id, 555)
            self.assertEqual(bot.delete_messages.await_count, 3)
            chunk_sizes = [len(call.args[1]) for call in bot.delete_messages.await_args_list]
            self.assertEqual(chunk_sizes, [100, 100, 50])

            # /broadcast schedules job and sends to 2 non-admin users
            bcast_msg = _make_message(
                chat_id=rt.admin_group_id,
                message_id=3,
                reply_to_message=SimpleNamespace(message_id=99),
            )
            await admin_cmds.handle_broadcast(
                SimpleNamespace(effective_user=admin, effective_chat=SimpleNamespace(id=rt.admin_group_id), message=bcast_msg),
                ctx,
            )
            self.assertEqual(len(jq.jobs), 1)
            result = await jq.jobs[0].callback(SimpleNamespace(job=jq.jobs[0], bot=bot))
            self.assertEqual(result, {"success": 2, "failed": 0})
            bot.send_message.assert_awaited_once()

        asyncio.run(_run())

    def test_register_core_handlers_on_real_ptb_app_keeps_bot_data_pickleable(self) -> None:
        plugin = _SampleMenuPlugin()
        rt, db_mgr, queue = _make_runtime(self.tmp, plugin=plugin)
        self.addCleanup(db_mgr.dispose)
        self.addCleanup(queue.close)

        rt.instance_cfg.data_dir.mkdir(parents=True, exist_ok=True)
        persistence = PicklePersistence(filepath=str(rt.instance_cfg.persistence_path))
        app = (
            ApplicationBuilder()
            .token(rt.instance_cfg.bot_token)
            .persistence(persistence=persistence)
            .build()
        )
        services = register_core_handlers(app, rt)

        self.assertTrue(plugin.custom_registered)
        self.assertIn("relay", services)
        self.assertIn("error_handler", services)
        # Critical: BotRuntime/Engine/Queue MUST NOT pollute bot_data -> pickle always succeeds
        raw = pickle.dumps(app.bot_data)
        self.assertIsInstance(raw, bytes)


if __name__ == "__main__":
    unittest.main()
