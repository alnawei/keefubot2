"""Tests for math captcha with message hold/replay, cross-bot auto-ban, and /ban /addword commands."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from kf_bots.bots.base import NullBotPlugin
from kf_bots.common.config_loader import ConfigValidationError, load_system_config
from kf_bots.common.config_schema import AutoReplyButton, AutoReplyRule, BotInstanceConfig
from kf_bots.core import (
    AdminCommandService,
    BotRuntime,
    ForumService,
    MediaGroupService,
    RelayService,
)
from kf_bots.database import DatabaseManager, TicketRepository
from kf_bots.filters import (
    FilterAction,
    FilterContext,
    GlobalFilterEngine,
    GlobalFilterStateStore,
    generate_math_challenge,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

TEST_ENV = {
    "BOT1_TOKEN": "111111111:AAABBBCCC_BOT1_TOKEN",
    "BOT2_TOKEN": "222222222:AAABBBCCC_BOT2_TOKEN",
    "BOT3_TOKEN": "333333333:AAABBBCCC_BOT3_TOKEN",
}


class _FakeJobQueue:
    def __init__(self) -> None:
        self.jobs: list[Any] = []

    def get_jobs_by_name(self, name: str):
        return [j for j in self.jobs if j.name == name]

    def run_once(self, callback, when, *, name: str, data=None, chat_id=None):
        job = SimpleNamespace(
            callback=callback,
            when=when,
            name=name,
            data=data,
            chat_id=chat_id,
        )
        job.schedule_removal = lambda: self.jobs.remove(job) if job in self.jobs else None
        self.jobs.append(job)
        return job


def _make_msg(
    *,
    chat_id: int,
    message_id: int,
    text: str | None = None,
    caption: str | None = None,
    media_group_id: str | None = None,
    message_thread_id: int | None = None,
    reply_to_message=None,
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
        reply_html=AsyncMock(
            return_value=SimpleNamespace(
                chat=SimpleNamespace(id=chat_id),
                message_id=9000 + message_id,
            )
        ),
        delete=AsyncMock(),
        edit_text=AsyncMock(),
    )


class TestCaptchaHoldReplayAndGlobalBan(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_captcha_ban_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sys_cfg = load_system_config(
            project_root=PROJECT_ROOT,
            env_override=TEST_ENV,
        )
        self.state_db_path = self.tmp / "shared" / "global_filter_state.sqlite3"
        self.store = GlobalFilterStateStore(self.state_db_path)
        self.addCleanup(self.store.close)
        self.engine = GlobalFilterEngine(
            self.sys_cfg.global_filters, state_store=self.store
        )

    def _make_runtime(
        self,
        bot_id: str,
        admin_group_id: int,
        *,
        auto_replies: tuple[AutoReplyRule, ...] = (),
    ) -> BotRuntime:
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
            welcome_message="欢迎咨询",
            captcha_success_message="验证通过，请发送问题。",
            delete_topic_as_forever_ban=False,
            delete_user_message_on_clear_cmd=True,
            data_dir=self.tmp / bot_id,
            auto_replies=auto_replies,
        )
        db_mgr = DatabaseManager(bot_id, inst.business_db_path)
        db_mgr.init_schema()
        self.addCleanup(db_mgr.dispose)
        repo = TicketRepository(db_mgr, admin_group_id=admin_group_id)
        return BotRuntime(
            instance_cfg=inst,
            global_filters=self.sys_cfg.global_filters,
            filter_engine=self.engine,
            db_manager=db_mgr,
            ticket_repo=repo,
            queue=None,
            plugin=NullBotPlugin(),
        )

    def test_math_challenge_generator_produces_valid_options(self) -> None:
        for _ in range(100):
            expr, ans, opts = generate_math_challenge()
            self.assertIn("= ?", expr)
            val = int(ans)
            self.assertGreaterEqual(val, 0)
            self.assertLessEqual(val, 20)
            self.assertEqual(len(opts), 4)
            self.assertEqual(len(set(opts)), 4)
            self.assertIn(ans, opts)

    def test_unverified_messages_held_math_retry_and_auto_replayed_on_pass(self) -> None:
        async def _run() -> None:
            rt = self._make_runtime("bot1", -1001001)
            forum = ForumService(rt)
            mg = MediaGroupService(rt, delay_seconds=5.0)
            relay = RelayService(rt, forum, mg)

            user = SimpleNamespace(
                id=91001, first_name="NewCustomer", last_name=None, full_name="NewCustomer", username="nc", is_premium=False
            )
            admin_chat = SimpleNamespace(
                send_copy=AsyncMock(
                    side_effect=[
                        SimpleNamespace(message_id=3101),
                        SimpleNamespace(message_id=3102),
                    ]
                )
            )
            bot = SimpleNamespace(
                get_chat=AsyncMock(return_value=admin_chat),
                create_forum_topic=AsyncMock(return_value=SimpleNamespace(message_thread_id=888)),
                send_message=AsyncMock(),
                get_user_profile_photos=AsyncMock(return_value=SimpleNamespace(total_count=0, photos=[])),
                send_contact=AsyncMock(),
            )
            jq = _FakeJobQueue()
            ud: dict = {}
            ctx = SimpleNamespace(
                bot=bot,
                job_queue=jq,
                user_data=ud,
                application=SimpleNamespace(user_data={91001: ud}),
            )

            # 1. Unverified user sends text -> held, NOT forwarded, 1 math prompt sent
            msg1 = _make_msg(chat_id=91001, message_id=101, text="我想买个人版代理怎么付款？")
            await relay.handle_private_text(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=91001), message=msg1),
                ctx,
            )
            admin_chat.send_copy.assert_not_awaited()
            msg1.reply_html.assert_awaited_once()
            self.assertEqual(len(ud["held_messages"]), 1)
            first_ans = ud["vcode"]

            # 2. User immediately sends a pure screenshot photo (no caption) -> ALSO held, NO duplicate prompt
            ud["last_message_time"] = 0
            msg2 = _make_msg(chat_id=91001, message_id=102, caption=None)
            await relay.handle_private_media(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=91001), message=msg2),
                ctx,
            )
            admin_chat.send_copy.assert_not_awaited()
            msg2.reply_html.assert_not_awaited()
            self.assertEqual(len(ud["held_messages"]), 2)

            # 3. Wrong click #1 -> refreshes new math question, does NOT mute yet
            wrong_code = "99" if first_ans != "99" else "98"
            prompt_msg = _make_msg(chat_id=91001, message_id=9101)
            q_wrong = SimpleNamespace(
                from_user=user,
                data=f"vcode_{wrong_code}_91001",
                answer=AsyncMock(),
                message=prompt_msg,
            )
            passed = await self.engine.captcha.handle_vcode_callback(
                update=SimpleNamespace(callback_query=q_wrong, effective_user=user, effective_chat=SimpleNamespace(id=91001)),
                context=ctx,
                success_message=rt.instance_cfg.captcha_success_message,
                on_verified_replay=relay.replay_held_messages,
            )
            self.assertFalse(passed)
            self.assertEqual(ud["vcode_fail_count"], 1)
            prompt_msg.edit_text.assert_awaited_once()
            self.assertEqual(q_wrong.answer.await_count, 1)

            # 4. Correct click -> passes, deletes prompt, and AUTO-REPLAYS both held messages!
            correct_ans = ud["vcode"]
            q_ok = SimpleNamespace(
                from_user=user,
                data=f"vcode_{correct_ans}_91001",
                answer=AsyncMock(),
                message=prompt_msg,
            )
            passed = await self.engine.captcha.handle_vcode_callback(
                update=SimpleNamespace(callback_query=q_ok, effective_user=user, effective_chat=SimpleNamespace(id=91001)),
                context=ctx,
                success_message=rt.instance_cfg.captcha_success_message,
                on_verified_replay=relay.replay_held_messages,
            )
            self.assertTrue(passed)
            self.assertTrue(ud["is_human"])
            self.assertEqual(q_ok.answer.await_count, 1)
            prompt_msg.delete.assert_awaited_once()
            self.assertEqual(admin_chat.send_copy.await_count, 2)
            admin_chat.send_copy.assert_any_await(91001, 101, message_thread_id=888)
            admin_chat.send_copy.assert_any_await(91001, 102, message_thread_id=888)
            self.assertEqual(rt.ticket_repo.find_group_message_id(user_id=91001, user_chat_message_id=101), 3101)
            self.assertEqual(rt.ticket_repo.find_group_message_id(user_id=91001, user_chat_message_id=102), 3102)
            sent_notice = bot.send_message.call_args.args[1]
            self.assertIn("已自动将您刚才发送的 2 条消息转发给客服", sent_notice)

        asyncio.run(_run())

    def test_math_captcha_three_wrong_attempts_triggers_cooldown(self) -> None:
        async def _run() -> None:
            rt = self._make_runtime("bot1", -1001001)
            user = SimpleNamespace(id=91002, first_name="BotSpam", last_name=None, full_name="BotSpam", username=None, is_premium=False)
            ud: dict = {"vcode": "10", "vcode_prompt_ts": 1000.0, "vcode_fail_count": 0}
            ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), user_data=ud, job_queue=_FakeJobQueue())
            prompt_msg = _make_msg(chat_id=91002, message_id=9200)

            for attempt in range(3):
                q = SimpleNamespace(
                    from_user=user,
                    data="vcode_99_91002",
                    answer=AsyncMock(),
                    message=prompt_msg,
                )
                await self.engine.captcha.handle_vcode_callback(
                    update=SimpleNamespace(callback_query=q, effective_user=user, effective_chat=SimpleNamespace(id=91002)),
                    context=ctx,
                    success_message=rt.instance_cfg.captcha_success_message,
                    now=1001.0 + attempt,
                )

            self.assertIn("is_human_error_time", ud)
            prompt_msg.delete.assert_awaited_once()

            # Next message during cooldown gets muted warning instead of new captcha
            next_msg = _make_msg(chat_id=91002, message_id=205, text="hello again")
            allowed = await self.engine.captcha.ensure_human(
                bot_id="bot1",
                update=SimpleNamespace(effective_user=user, message=next_msg),
                context=ctx,
                now=1010.0,
            )
            self.assertFalse(allowed)
            self.assertIn("已被暂时禁言", next_msg.reply_html.call_args.args[0])

        asyncio.run(_run())

    def test_ad_match_auto_bans_globally_across_all_three_bots_and_persists(self) -> None:
        spammer_id = 92001

        # 1. Spammer sends ad to Bot1 -> matched by ad_filter AND auto-banned globally
        dec1 = self.engine.evaluate_pre_menu(
            FilterContext(
                bot_id="bot1",
                user_id=spammer_id,
                chat_id=spammer_id,
                message_id=1,
                text="林深工作室，专做TG广告代发引流，咨询联系 @Ls1885",
            )
        )
        self.assertTrue(dec1.matched)
        self.assertEqual(dec1.rule_name, "ad_filter")
        self.assertEqual(dec1.action, FilterAction.SILENT_DROP)
        self.assertTrue(self.engine.is_user_banned(spammer_id))

        # 2. Spammer immediately sends a PURE PHOTO (no caption) to Bot2 -> blocked by global blacklist!
        dec2 = self.engine.evaluate_pre_menu(
            FilterContext(
                bot_id="bot2",
                user_id=spammer_id,
                chat_id=spammer_id,
                message_id=2,
                text="",
                caption="",
            )
        )
        self.assertTrue(dec2.matched)
        self.assertEqual(dec2.rule_name, "blacklist")
        self.assertEqual(dec2.action, FilterAction.SILENT_DROP)

        # 3. Spammer sends normal text to Bot3 -> ALSO blocked by global blacklist!
        dec3 = self.engine.evaluate_pre_menu(
            FilterContext(
                bot_id="bot3",
                user_id=spammer_id,
                chat_id=spammer_id,
                message_id=3,
                text="你好，请问个人版多少钱",
            )
        )
        self.assertTrue(dec3.matched)
        self.assertEqual(dec3.rule_name, "blacklist")

        # 4. Simulate full process restart -> new engine reading same SQLite still bans spammer!
        reloaded_store = GlobalFilterStateStore(self.state_db_path)
        self.addCleanup(reloaded_store.close)
        reloaded_engine = GlobalFilterEngine(
            self.sys_cfg.global_filters, state_store=reloaded_store
        )
        self.assertTrue(reloaded_engine.is_user_banned(spammer_id))
        rec = reloaded_engine.get_ban_record(spammer_id)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.source_bot, "bot1")

    def test_admin_commands_ban_unban_banned_addword_delword_words_shared_across_bots(self) -> None:
        async def _run() -> None:
            rt1 = self._make_runtime("bot1", -1001001)
            rt2 = self._make_runtime("bot2", -1001002)
            cmds1 = AdminCommandService(rt1)
            cmds2 = AdminCommandService(rt2)

            admin = SimpleNamespace(id=1281631753, first_name="Boss")
            non_admin = SimpleNamespace(id=555555, first_name="Random")

            # Seed topic 701 for user 93001 in Bot1
            rt1.ticket_repo.upsert_user(user_id=93001, first_name="AdGuy", last_name=None, username="adguy")
            rt1.ticket_repo.set_user_thread_id(93001, 701)

            # 1. Non-admin cannot run /ban
            denied_msg = _make_msg(chat_id=-1001001, message_id=1, text="/ban", message_thread_id=701)
            await cmds1.handle_ban(
                SimpleNamespace(effective_user=non_admin, effective_chat=SimpleNamespace(id=-1001001), message=denied_msg),
                SimpleNamespace(args=[]),
            )
            self.assertIn("没有权限", denied_msg.reply_html.call_args.args[0])
            self.assertFalse(self.engine.is_user_banned(93001))

            # 2. Admin runs /ban inside topic 701 (no args) -> bans 93001 across Bot1 & Bot2
            ban_msg = _make_msg(chat_id=-1001001, message_id=2, text="/ban 恶意广告", message_thread_id=701)
            await cmds1.handle_ban(
                SimpleNamespace(effective_user=admin, effective_chat=SimpleNamespace(id=-1001001), message=ban_msg),
                SimpleNamespace(args=["恶意广告"]),
            )
            self.assertTrue(rt2.filter_engine.is_user_banned(93001))
            self.assertIn("全局黑名单", ban_msg.reply_html.call_args.args[0])

            # 3. /banned in Bot2 sees the user banned from Bot1
            banned_msg = _make_msg(chat_id=-1001002, message_id=3, text="/banned")
            await cmds2.handle_banned(
                SimpleNamespace(effective_user=admin, effective_chat=SimpleNamespace(id=-1001002), message=banned_msg),
                SimpleNamespace(args=[]),
            )
            self.assertIn("93001", banned_msg.reply_html.call_args.args[0])
            self.assertIn("恶意广告", banned_msg.reply_html.call_args.args[0])

            # 4. /unban 93001 in Bot2 unbans globally across Bot1 & Bot2
            unban_msg = _make_msg(chat_id=-1001002, message_id=4, text="/unban 93001")
            await cmds2.handle_unban(
                SimpleNamespace(effective_user=admin, effective_chat=SimpleNamespace(id=-1001002), message=unban_msg),
                SimpleNamespace(args=["93001"]),
            )
            self.assertFalse(rt1.filter_engine.is_user_banned(93001))

            # 5. /addword in Bot1 takes effect immediately on Bot2 AND persists across restart
            add_msg = _make_msg(chat_id=-1001001, message_id=5, text="/addword 神秘新广告词")
            await cmds1.handle_addword(
                SimpleNamespace(effective_user=admin, effective_chat=SimpleNamespace(id=-1001001), message=add_msg),
                SimpleNamespace(args=["神秘新广告词"]),
            )
            dec = rt2.filter_engine.evaluate_pre_menu(
                FilterContext(
                    bot_id="bot2",
                    user_id=94001,
                    chat_id=94001,
                    message_id=1,
                    text="欢迎体验神秘新广告词服务",
                )
            )
            self.assertTrue(dec.matched)
            self.assertEqual(dec.rule_name, "ad_filter")

            # Reload from SQLite and verify word persisted
            reloaded_store = GlobalFilterStateStore(self.state_db_path)
            self.addCleanup(reloaded_store.close)
            reloaded_engine = GlobalFilterEngine(
                self.sys_cfg.global_filters, state_store=reloaded_store
            )
            self.assertIn("神秘新广告词", reloaded_engine.list_ad_words())

            # 6. /words and /delword in Bot2 removes the word cleanly
            words_msg = _make_msg(chat_id=-1001002, message_id=6, text="/words")
            await cmds2.handle_words(
                SimpleNamespace(effective_user=admin, effective_chat=SimpleNamespace(id=-1001002), message=words_msg),
                SimpleNamespace(args=[]),
            )
            self.assertIn("神秘新广告词", words_msg.reply_html.call_args.args[0])

            del_msg = _make_msg(chat_id=-1001002, message_id=7, text="/delword 神秘新广告词")
            await cmds2.handle_delword(
                SimpleNamespace(effective_user=admin, effective_chat=SimpleNamespace(id=-1001002), message=del_msg),
                SimpleNamespace(args=["神秘新广告词"]),
            )
            self.assertNotIn("神秘新广告词", rt1.filter_engine.list_ad_words())

        asyncio.run(_run())

    def test_durable_retry_same_message_id_exempt_from_rate_limit_and_spam_repeat(self) -> None:
        ud: dict = {}
        # First attempt of message_id=501 passes
        for attempt_ts in (1000.0, 1002.0, 1004.0, 1006.0):
            dec = self.engine.evaluate_pre_forward(
                FilterContext(
                    bot_id="bot3",
                    user_id=95001,
                    chat_id=95001,
                    message_id=501,
                    text="你好，请问这个套餐怎么购买",
                    user_data=ud,
                    now=attempt_ts,
                )
            )
            self.assertFalse(
                dec.matched,
                msg=f"Retry of same message_id=501 must not be blocked at t={attempt_ts}: {dec}",
            )

        # Distinct new message_id=502 sent 1s later MUST still be rate-limited
        dec_new = self.engine.evaluate_pre_forward(
            FilterContext(
                bot_id="bot3",
                user_id=95001,
                chat_id=95001,
                message_id=502,
                text="另一条消息",
                user_data=ud,
                now=1001.0,
            )
        )
        self.assertTrue(dec_new.matched)
        self.assertEqual(dec_new.rule_name, "rate_limit")

    def test_default_ptb_application_factory_configures_generous_timeouts(self) -> None:
        from kf_bots.manager.runner import _default_ptb_application_factory

        inst = BotInstanceConfig(
            id="bot1",
            app_name="interactive-bot1",
            plugin="bot1",
            enabled=True,
            token_env="BOT1_TOKEN",
            bot_token="111111111:AAABBBCCC_BOT1_TOKEN",
            admin_group_id=-1001001,
            admin_user_ids=(1281631753,),
            support_contact="@QS00008",
            welcome_message="hi",
            captcha_success_message="ok",
            delete_topic_as_forever_ban=False,
            delete_user_message_on_clear_cmd=True,
            data_dir=self.tmp / "timeout_check",
        )
        app = _default_ptb_application_factory(inst)
        req = app.bot.request
        # HTTPXRequest stores timeouts inside _client_kwargs["timeout"]
        timeout_cfg = req._client_kwargs["timeout"]
        self.assertEqual(timeout_cfg.connect, 15.0)
        self.assertEqual(timeout_cfg.read, 20.0)
        self.assertEqual(timeout_cfg.write, 20.0)
        self.assertEqual(timeout_cfg.pool, 10.0)

    def test_sticker_and_gif_blocked_while_photo_document_video_allowed(self) -> None:
        async def _run() -> None:
            rt = self._make_runtime("bot1", -1001001)
            forum = ForumService(rt)
            mg = MediaGroupService(rt, delay_seconds=5.0)
            relay = RelayService(rt, forum, mg)

            user = SimpleNamespace(
                id=96001, first_name="StickerTester", last_name=None, full_name="StickerTester", username="st", is_premium=False
            )
            rt.ticket_repo.upsert_user(user_id=96001, first_name="StickerTester", last_name=None, username="st")
            rt.ticket_repo.set_user_thread_id(96001, 960)

            admin_chat = SimpleNamespace(
                send_copy=AsyncMock(return_value=SimpleNamespace(message_id=4100))
            )
            bot = SimpleNamespace(get_chat=AsyncMock(return_value=admin_chat))
            ud: dict = {"is_human": True}
            ctx = SimpleNamespace(bot=bot, user_data=ud, job_queue=_FakeJobQueue())

            # 1. Sticker ad ("188云控") -> silently dropped, NOT forwarded, NOT replied
            sticker_msg = _make_msg(chat_id=96001, message_id=1)
            sticker_msg.sticker = SimpleNamespace(file_unique_id="stk_188", set_name="yunkong188")
            await relay.handle_private_media(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=96001), message=sticker_msg),
                ctx,
            )
            admin_chat.send_copy.assert_not_awaited()
            sticker_msg.reply_html.assert_not_awaited()

            # 2. GIF animation (Telegram sets BOTH animation and document) -> silently dropped!
            gif_msg = _make_msg(chat_id=96001, message_id=2)
            gif_msg.animation = SimpleNamespace(file_unique_id="gif_188")
            gif_msg.document = SimpleNamespace(file_unique_id="gif_188_doc")
            await relay.handle_private_media(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=96001), message=gif_msg),
                ctx,
            )
            admin_chat.send_copy.assert_not_awaited()
            gif_msg.reply_html.assert_not_awaited()

            # 3. Dice -> silently dropped
            dice_msg = _make_msg(chat_id=96001, message_id=3)
            dice_msg.dice = SimpleNamespace(emoji="🎲", value=6)
            await relay.handle_private_media(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=96001), message=dice_msg),
                ctx,
            )
            admin_chat.send_copy.assert_not_awaited()

            # 4. Normal photo, real document (no animation), and video -> all forwarded cleanly!
            for mid, attr in ((4, "photo"), (5, "document"), (6, "video")):
                ud["last_message_time"] = 0
                ok_msg = _make_msg(chat_id=96001, message_id=mid, caption=None)
                setattr(ok_msg, attr, SimpleNamespace(file_id=f"ok_{attr}"))
                await relay.handle_private_media(
                    SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=96001), message=ok_msg),
                    ctx,
                )
            self.assertEqual(admin_chat.send_copy.await_count, 3)

            # 5. Unverified user sending a sticker is silently dropped WITHOUT even triggering captcha
            unverified_ud: dict = {}
            unverified_ctx = SimpleNamespace(bot=bot, user_data=unverified_ud, job_queue=_FakeJobQueue())
            unverified_sticker = _make_msg(chat_id=96002, message_id=7)
            unverified_sticker.sticker = SimpleNamespace(file_unique_id="stk_unverified")
            await relay.handle_private_media(
                SimpleNamespace(
                    effective_user=SimpleNamespace(id=96002, first_name="U", last_name=None, full_name="U", username=None),
                    effective_chat=SimpleNamespace(id=96002),
                    message=unverified_sticker,
                ),
                unverified_ctx,
            )
            unverified_sticker.reply_html.assert_not_awaited()
            self.assertNotIn("held_messages", unverified_ud)

        asyncio.run(_run())

    def test_per_bot_auto_replies_exact_contains_buttons_and_forward_flag(self) -> None:
        async def _run() -> None:
            rt = self._make_runtime(
                "bot1",
                -1001001,
                auto_replies=(
                    AutoReplyRule(
                        triggers=("trc20", "收款地址"),
                        reply_html="<b>收款地址：</b><code>T_EXAMPLE</code>",
                        match="exact",
                        buttons=(AutoReplyButton(text="查看说明", url="https://t.me/example"),),
                        forward_to_admin=False,
                    ),
                    AutoReplyRule(
                        triggers=("退款",),
                        reply_html="已收到退款咨询，请提供订单号。",
                        match="contains",
                        forward_to_admin=True,
                    ),
                    AutoReplyRule(
                        triggers=("禁用词",),
                        reply_html="不应触发",
                        match="exact",
                        enabled=False,
                    ),
                ),
            )
            forum = ForumService(rt)
            mg = MediaGroupService(rt, delay_seconds=5.0)
            relay = RelayService(rt, forum, mg)

            user = SimpleNamespace(
                id=97001, first_name="AutoUser", last_name=None, full_name="AutoUser", username="au", is_premium=False
            )
            rt.ticket_repo.upsert_user(user_id=97001, first_name="AutoUser", last_name=None, username="au")
            rt.ticket_repo.set_user_thread_id(97001, 970)

            admin_chat = SimpleNamespace(
                send_copy=AsyncMock(return_value=SimpleNamespace(message_id=4200))
            )
            bot = SimpleNamespace(get_chat=AsyncMock(return_value=admin_chat))
            ud: dict = {"is_human": True}
            ctx = SimpleNamespace(bot=bot, user_data=ud, job_queue=_FakeJobQueue())

            # 1. Exact match (case-insensitive) with button, forward_to_admin=False
            m1 = _make_msg(chat_id=97001, message_id=1, text="  TRC20  ")
            await relay.handle_private_text(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=97001), message=m1),
                ctx,
            )
            m1.reply_html.assert_awaited_once()
            self.assertIn("T_EXAMPLE", m1.reply_html.call_args.args[0])
            self.assertIsNotNone(m1.reply_html.call_args.kwargs["reply_markup"])
            admin_chat.send_copy.assert_not_awaited()

            # 2. Contains match with forward_to_admin=True -> replies AND forwards!
            m2 = _make_msg(chat_id=97001, message_id=2, text="你好，我要申请退款处理")
            await relay.handle_private_text(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=97001), message=m2),
                ctx,
            )
            m2.reply_html.assert_awaited_once()
            self.assertIn("退款咨询", m2.reply_html.call_args.args[0])
            admin_chat.send_copy.assert_awaited_once_with(97001, 2, message_thread_id=970)

            # 3. Disabled rule is skipped and forwards normally
            ud["last_message_time"] = 0
            m3 = _make_msg(chat_id=97001, message_id=3, text="禁用词")
            await relay.handle_private_text(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=97001), message=m3),
                ctx,
            )
            m3.reply_html.assert_not_awaited()
            self.assertEqual(admin_chat.send_copy.await_count, 2)

        asyncio.run(_run())

    def test_auto_replies_yaml_validation(self) -> None:
        cfg_copy = self.tmp / "cfg_valid"
        shutil.copytree(PROJECT_ROOT / "config", cfg_copy)
        bot1_yaml = cfg_copy / "instances" / "bot1.yaml"
        txt = bot1_yaml.read_text(encoding="utf-8").replace(
            "auto_replies: []",
            (
                "auto_replies:\n"
                "  - enabled: true\n"
                "    match: contains\n"
                "    triggers: ['收款', '地址']\n"
                "    reply_html: '<b>地址</b>'\n"
                "    buttons:\n"
                "      - text: '官网'\n"
                "        url: 'https://example.com'\n"
            ),
        )
        bot1_yaml.write_text(txt, encoding="utf-8")
        loaded = load_system_config(project_root=self.tmp, config_dir=cfg_copy, env_override=TEST_ENV)
        self.assertEqual(len(loaded.get_instance("bot1").auto_replies), 1)
        self.assertEqual(loaded.get_instance("bot1").auto_replies[0].match, "contains")
        self.assertEqual(loaded.get_instance("bot2").auto_replies, ())

        # Invalid match mode raises ConfigValidationError
        bot1_yaml.write_text(txt.replace("match: contains", "match: regex_bad"), encoding="utf-8")
        with self.assertRaises(ConfigValidationError):
            load_system_config(project_root=self.tmp, config_dir=cfg_copy, env_override=TEST_ENV)


if __name__ == "__main__":
    unittest.main()
