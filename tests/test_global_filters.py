"""Batch 2 verification tests for the unified global filtering engine."""

from __future__ import annotations

import asyncio
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from kf_bots.common.config_loader import load_system_config
from kf_bots.common.config_schema import (
    AdFilterConfig,
    BlacklistConfig,
    CaptchaConfig,
    GlobalFiltersConfig,
    GreetingGuardConfig,
    RateLimitConfig,
    SensitiveWordConfig,
    SpamFilterConfig,
)
from kf_bots.filters import (
    BaseFilterRule,
    CaptchaService,
    FilterAction,
    FilterContext,
    FilterDecision,
    FilterStage,
    GlobalFilterEngine,
    GlobalFilterStateStore,
)
from kf_bots.manager.bot_manager import BotManager

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_full_global_filters() -> GlobalFiltersConfig:
    ad_regex = (r"(?:免费领|日赚\d+|加微[a-z0-9]+)",)
    sw_regex = (r"违禁正则\d+",)
    return GlobalFiltersConfig(
        blacklist=BlacklistConfig(enabled=True, blocked_user_ids=frozenset({999001})),
        ad_filter=AdFilterConfig(
            enabled=True,
            scopes=frozenset({"text", "caption"}),
            block_media_group=True,
            action="silent_drop",
            exact_words=("精准广告词",),
            contains_words=("快搜百万", "锁定低价", "退订广告"),
            regex_patterns=ad_regex,
            compiled_regexes=tuple(re.compile(p, re.IGNORECASE) for p in ad_regex),
        ),
        sensitive_word=SensitiveWordConfig(
            enabled=True,
            scopes=frozenset({"text", "caption"}),
            block_media_group=True,
            action="silent_drop",
            exact_words=("精确敏感词",),
            contains_words=("敏感违禁",),
            regex_patterns=sw_regex,
            compiled_regexes=tuple(re.compile(p, re.IGNORECASE) for p in sw_regex),
        ),
        spam_filter=SpamFilterConfig(
            enabled=True,
            block_media_group=True,
            action="silent_drop",
            max_repeat_count=3,
            repeat_window_seconds=60,
            max_text_length=200,
        ),
        greeting_guard=GreetingGuardConfig(
            enabled=True,
            scopes=frozenset({"text"}),
            action="reply_and_drop",
            exact_words=("1", "你好", "在吗", "有人吗", "客服", "hi", "人工", "人工客服", "hello"),
            reply_html="🤖 <b>系统提示：</b>\n\n为了节约您的时间，请<b>直接详细说明您的问题</b>，或发送<b>订单截图</b>。",
        ),
        rate_limit=RateLimitConfig(
            enabled=True,
            interval_seconds=5,
            exempt_same_media_group=True,
            reply_html="请不要频繁发送消息。",
        ),
        captcha=CaptchaConfig(enabled=False, imgs_dir=PROJECT_ROOT / "assets" / "imgs"),
    )


class TestGlobalFilterEngine(unittest.TestCase):
    def test_all_bots_in_manager_share_identical_global_filter_engine(self) -> None:
        sys_cfg = load_system_config(
            project_root=PROJECT_ROOT,
            env_override={
                "BOT1_TOKEN": "111111111:AAABBBCCC_BOT1_TOKEN",
                "BOT2_TOKEN": "222222222:AAABBBCCC_BOT2_TOKEN",
                "BOT3_TOKEN": "333333333:AAABBBCCC_BOT3_TOKEN",
            },
        )
        manager = BotManager(sys_cfg)
        r1 = manager.runners["bot1"]
        r2 = manager.runners["bot2"]
        r3 = manager.runners["bot3"]

        self.assertIs(r1.filter_engine, manager.filter_engine)
        self.assertIs(r2.filter_engine, manager.filter_engine)
        self.assertIs(r3.filter_engine, manager.filter_engine)
        self.assertIs(r1.filter_engine.state_store, r2.filter_engine.state_store)
        self.assertEqual(manager.filter_engine.captcha.enabled, sys_cfg.global_filters.captcha.enabled)
        self.assertEqual(manager.filter_engine.captcha.cfg.mode, "math")

    def test_ad_filter_exact_contains_regex_on_text_and_caption_silent_drop(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())

        cases = [
            ("text", "精准广告词", ""),
            ("text", "欢迎点击快搜百万频道", ""),
            ("text", "兼职日赚500元", ""),
            ("caption", "", "限时锁定低价通道"),
            ("caption", "", "点击免费领资料"),
        ]
        for _scope, text, caption in cases:
            ctx = FilterContext(
                bot_id="bot1",
                user_id=1001,
                chat_id=1001,
                message_id=1,
                text=text,
                caption=caption,
            )
            dec = engine.evaluate_pre_menu(ctx)
            self.assertTrue(dec.matched, msg=f"Should match ad: {text or caption}")
            self.assertEqual(dec.rule_name, "ad_filter")
            self.assertEqual(dec.action, FilterAction.SILENT_DROP)
            self.assertIsNone(dec.reply_html)
            self.assertTrue(dec.block_media_group)

    def test_sensitive_word_exact_contains_regex(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())

        for text, caption in [
            ("精确敏感词", ""),
            ("包含敏感违禁内容", ""),
            ("", "测试违禁正则999"),
        ]:
            ctx = FilterContext(
                bot_id="bot2",
                user_id=1002,
                chat_id=1002,
                message_id=2,
                text=text,
                caption=caption,
            )
            dec = engine.evaluate_pre_menu(ctx)
            self.assertTrue(dec.matched)
            self.assertEqual(dec.rule_name, "sensitive_word")
            self.assertEqual(dec.action, FilterAction.SILENT_DROP)

    def test_media_group_whole_album_blocking(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())
        bot1_user_data: dict = {}
        bot2_user_data: dict = {}

        # Photo #1 of album has ad caption -> triggers silent drop and marks whole album blocked
        ctx1 = FilterContext(
            bot_id="bot1",
            user_id=2001,
            chat_id=2001,
            message_id=10,
            caption="退订广告点击这里",
            media_group_id="mg_888",
            user_data=bot1_user_data,
        )
        dec1 = engine.evaluate_pre_menu(ctx1)
        self.assertTrue(dec1.matched)
        self.assertEqual(dec1.action, FilterAction.SILENT_DROP)
        self.assertTrue(engine.is_media_group_blocked(bot1_user_data, "mg_888", consume=False))
        # Isolated per-bot user_data: bot2 is unaffected
        self.assertFalse(engine.is_media_group_blocked(bot2_user_data, "mg_888", consume=False))

        # Delayed media group sender checks the block marker -> drops whole album
        self.assertTrue(engine.is_media_group_blocked(bot1_user_data, "mg_888", consume=True))
        # Even a late-arriving photo within TTL still sees the album as blocked
        self.assertTrue(engine.is_media_group_blocked(bot1_user_data, "mg_888", consume=False))

    def test_media_group_ad_at_first_middle_last_and_delayed_out_of_order(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())

        for ad_pos in (0, 1, 2):
            ud: dict = {}
            gid = f"album_pos_{ad_pos}"
            # Simulate 3 photos arriving with ad caption at first (0), middle (1), or last (2)
            for idx in range(3):
                caption = "限时锁定低价通道" if idx == ad_pos else ""
                ctx = FilterContext(
                    bot_id="bot1",
                    user_id=2100 + ad_pos,
                    chat_id=2100 + ad_pos,
                    message_id=100 + idx,
                    caption=caption,
                    media_group_id=gid,
                    user_data=ud,
                    now=1000.0 + idx * 0.5,
                )
                dec = engine.evaluate_pre_menu(ctx)
                if idx == ad_pos:
                    self.assertTrue(dec.matched)
                    self.assertEqual(dec.action, FilterAction.SILENT_DROP)
                else:
                    self.assertFalse(dec.matched)

            # Before delayed flush (e.g. t=1005.0), the whole album MUST be marked blocked
            self.assertTrue(
                engine.is_media_group_blocked(ud, gid, consume=True, now=1005.0),
                msg=f"Album must be blocked when ad is at position {ad_pos}",
            )
            # Even if a delayed 4th photo arrives out-of-order at t=1008.0, it stays blocked!
            self.assertTrue(
                engine.is_media_group_blocked(ud, gid, consume=False, now=1008.0),
                msg="Delayed late-arriving photo in blocked album must still be blocked",
            )
            # After TTL expires (t=1200.0), entry is cleanly expired
            self.assertFalse(engine.is_media_group_blocked(ud, gid, consume=False, now=1200.0))

    def test_greeting_guard_allows_business_messages_containing_greeting_words(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())

        business_messages = [
            "你好，我要购买商品",
            "你好，请问怎么充值",
            "在吗，我的订单号 20261226 没到账",
            "hello 我想开通独享代理",
            "人工客服帮我查一下账号",
            "1 个月代理多少钱",
        ]
        for idx, msg in enumerate(business_messages):
            ctx = FilterContext(
                bot_id="bot1",
                user_id=3100 + idx,
                chat_id=3100 + idx,
                message_id=1,
                text=msg,
                user_data={},
                now=1000.0,
            )
            self.assertFalse(engine.evaluate_pre_menu(ctx).matched)
            self.assertFalse(
                engine.evaluate_pre_forward(ctx).matched,
                msg=f"Business message containing greeting word must pass: {msg!r}",
            )

    def test_same_user_state_isolated_across_bot1_bot2_bot3_with_shared_engine(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())
        same_user_id = 77777
        ud_bot1: dict = {}
        ud_bot2: dict = {}
        ud_bot3: dict = {}

        # 1. Rate limit triggered on bot1 must NOT affect same user on bot2 or bot3
        self.assertFalse(
            engine.evaluate_pre_forward(
                FilterContext(bot_id="bot1", user_id=same_user_id, chat_id=same_user_id, message_id=1, text="咨询一", user_data=ud_bot1, now=100.0)
            ).matched
        )
        self.assertTrue(
            engine.evaluate_pre_forward(
                FilterContext(bot_id="bot1", user_id=same_user_id, chat_id=same_user_id, message_id=2, text="咨询二", user_data=ud_bot1, now=101.0)
            ).matched
        )
        self.assertFalse(
            engine.evaluate_pre_forward(
                FilterContext(bot_id="bot2", user_id=same_user_id, chat_id=same_user_id, message_id=1, text="咨询一", user_data=ud_bot2, now=101.0)
            ).matched
        )
        self.assertFalse(
            engine.evaluate_pre_forward(
                FilterContext(bot_id="bot3", user_id=same_user_id, chat_id=same_user_id, message_id=1, text="咨询一", user_data=ud_bot3, now=101.0)
            ).matched
        )

        # 2. Spam & media group block on bot1 must NOT bleed into bot2/bot3
        engine.evaluate_pre_menu(
            FilterContext(
                bot_id="bot1",
                user_id=same_user_id,
                chat_id=same_user_id,
                message_id=3,
                caption="快搜百万",
                media_group_id="shared_mg",
                user_data=ud_bot1,
                now=102.0,
            )
        )
        self.assertTrue(engine.is_media_group_blocked(ud_bot1, "shared_mg", now=103.0))
        self.assertFalse(engine.is_media_group_blocked(ud_bot2, "shared_mg", now=103.0))
        self.assertFalse(engine.is_media_group_blocked(ud_bot3, "shared_mg", now=103.0))

        # 3. Captcha state on bot1 must NOT bleed into bot2/bot3
        ud_bot1["is_human"] = True
        self.assertFalse(ud_bot2.get("is_human", False))
        self.assertFalse(ud_bot3.get("is_human", False))

        # 4. Same global ad rule applies identically across all 3 bots
        for bid, ud in (("bot1", ud_bot1), ("bot2", ud_bot2), ("bot3", ud_bot3)):
            dec = engine.evaluate_pre_menu(
                FilterContext(bot_id=bid, user_id=same_user_id, chat_id=same_user_id, message_id=9, text="快搜百万广告", user_data=ud, now=110.0)
            )
            self.assertTrue(dec.matched)
            self.assertEqual(dec.action, FilterAction.SILENT_DROP)

    def test_global_blacklist_and_admin_bypass(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())

        blocked_ctx = FilterContext(
            bot_id="bot3",
            user_id=999001,
            chat_id=999001,
            message_id=3,
            text="我的订单号是 12345",
        )
        dec = engine.evaluate_pre_menu(blocked_ctx)
        self.assertTrue(dec.matched)
        self.assertEqual(dec.rule_name, "blacklist")
        self.assertEqual(dec.action, FilterAction.SILENT_DROP)

        # Admin bypasses filter rules
        admin_ctx = FilterContext(
            bot_id="bot3",
            user_id=999001,
            chat_id=999001,
            message_id=4,
            text="快搜百万",
            is_admin=True,
        )
        self.assertFalse(engine.evaluate_pre_menu(admin_ctx).matched)

    def test_greeting_guard_replies_friendly_hint_only_on_plain_text(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())

        # Plain text greeting -> friendly reply_and_drop
        for greeting in ("你好", "在吗", "HI", "Hello", "1", "人工客服"):
            ctx = FilterContext(
                bot_id="bot1",
                user_id=3001,
                chat_id=3001,
                message_id=5,
                text=greeting,
                user_data={},
            )
            self.assertFalse(engine.evaluate_pre_menu(ctx).matched)
            dec = engine.evaluate_pre_forward(ctx)
            self.assertTrue(dec.matched)
            self.assertEqual(dec.rule_name, "greeting_guard")
            self.assertEqual(dec.action, FilterAction.REPLY_AND_DROP)
            self.assertIn("系统提示", dec.reply_html or "")

        # Image with caption "你好" MUST NOT be dropped by greeting_guard
        img_ctx = FilterContext(
            bot_id="bot1",
            user_id=3002,
            chat_id=3002,
            message_id=6,
            caption="你好",
            user_data={},
            now=1000.0,
        )
        self.assertFalse(engine.evaluate_pre_menu(img_ctx).matched)
        self.assertFalse(engine.evaluate_pre_forward(img_ctx).matched)

    def test_rate_limit_enforced_and_exempts_same_media_group(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())
        ud: dict = {}

        # Normal message 1 accepted
        c1 = FilterContext(bot_id="bot1", user_id=4001, chat_id=4001, message_id=1, text="问题一", user_data=ud, now=100.0)
        self.assertFalse(engine.evaluate_pre_forward(c1).matched)

        # Normal message 2 within 5s rate limited
        c2 = FilterContext(bot_id="bot1", user_id=4001, chat_id=4001, message_id=2, text="问题二", user_data=ud, now=102.0)
        d2 = engine.evaluate_pre_forward(c2)
        self.assertTrue(d2.matched)
        self.assertEqual(d2.rule_name, "rate_limit")
        self.assertEqual(d2.action, FilterAction.REPLY_AND_DROP)

        # After 5s, album of 3 photos sent in same second: all 3 must pass without false rate limit!
        for idx in range(3):
            photo_ctx = FilterContext(
                bot_id="bot1",
                user_id=4001,
                chat_id=4001,
                message_id=10 + idx,
                caption="订单截图" if idx == 0 else "",
                media_group_id="album_55",
                user_data=ud,
                now=106.0 + idx * 0.05,
            )
            dec = engine.evaluate_pre_forward(photo_ctx)
            self.assertFalse(dec.matched, msg=f"Album photo #{idx} should not be rate limited")

    def test_spam_filter_repeated_flood_and_max_length(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())
        ud: dict = {}

        # 3 identical messages spaced past rate_limit (10s apart, within 60s window)
        for i in range(3):
            ctx = FilterContext(
                bot_id="bot2",
                user_id=5001,
                chat_id=5001,
                message_id=i + 1,
                text="重复刷屏垃圾内容",
                user_data=ud,
                now=1000.0 + i * 10.0,
            )
            dec = engine.evaluate_pre_forward(ctx)
            if i < 2:
                self.assertFalse(dec.matched)
            else:
                self.assertTrue(dec.matched)
                self.assertEqual(dec.rule_name, "spam_filter")
                self.assertEqual(dec.action, FilterAction.SILENT_DROP)

        # Oversized text
        long_ctx = FilterContext(
            bot_id="bot2",
            user_id=5002,
            chat_id=5002,
            message_id=99,
            text="A" * 201,
            user_data={},
            now=2000.0,
        )
        long_dec = engine.evaluate_pre_forward(long_ctx)
        self.assertTrue(long_dec.matched)
        self.assertEqual(long_dec.rule_name, "spam_filter")

    def test_bot1_and_bot2_menu_buttons_never_blocked_by_pre_menu(self) -> None:
        sys_cfg = load_system_config(
            project_root=PROJECT_ROOT,
            env_override={
                "BOT1_TOKEN": "111111111:AAABBBCCC_BOT1_TOKEN",
                "BOT2_TOKEN": "222222222:AAABBBCCC_BOT2_TOKEN",
                "BOT3_TOKEN": "333333333:AAABBBCCC_BOT3_TOKEN",
            },
        )
        engine = GlobalFilterEngine(
            sys_cfg.global_filters, state_store=GlobalFilterStateStore(None)
        )

        all_menu_buttons = [
            # Bot1 / Bot3 buttons
            "✈️ 代理个人版",
            "✈️ 代理独享版",
            "✨ 代开飞机会员",
            "🆙 飞机账号",
            "🌍 全球VPN定制",
            "🔰 实名人脸",
            # Bot2 buttons
            "🌐 官网地址",
            "✈️ Telegram专用代理",
        ]
        for label in all_menu_buttons:
            ctx = FilterContext(bot_id="bot1", user_id=6001, chat_id=6001, message_id=1, text=label)
            self.assertFalse(
                engine.evaluate_pre_menu(ctx).matched,
                msg=f"Menu button {label!r} must never be blocked in pre_menu",
            )

    def test_custom_rule_extensibility(self) -> None:
        engine = GlobalFilterEngine(_make_full_global_filters())

        class _ExternalLinkRule(BaseFilterRule):
            name = "external_link"
            stage = FilterStage.PRE_MENU
            priority = 25

            def evaluate(self, ctx: FilterContext) -> FilterDecision:
                if "t.me/spamchannel" in (ctx.text or ctx.caption):
                    return FilterDecision(
                        matched=True,
                        rule_name=self.name,
                        action=FilterAction.SILENT_DROP,
                        reason="external spam link",
                        block_media_group=True,
                    )
                return FilterDecision.allow(self.name)

        engine.register_rule(_ExternalLinkRule())
        ctx = FilterContext(bot_id="bot1", user_id=7001, chat_id=7001, message_id=1, text="进群 t.me/spamchannel")
        dec = engine.evaluate_pre_menu(ctx)
        self.assertTrue(dec.matched)
        self.assertEqual(dec.rule_name, "external_link")

    def test_optional_captcha_default_off_and_single_answer_when_enabled(self) -> None:
        async def _run() -> None:
            # 1. Default OFF: never blocks or alters normal user flow
            disabled_service = CaptchaService(CaptchaConfig(enabled=False))
            allowed = await disabled_service.ensure_human(
                bot_id="bot1",
                update=SimpleNamespace(effective_user=SimpleNamespace(id=8001, first_name="A")),
                context=SimpleNamespace(user_data={}, bot_data={}),
            )
            self.assertTrue(allowed)

            # 2. Explicitly enabled: verify callback answers EXACTLY ONCE (fixes main2 double-answer bug)
            enabled_service = CaptchaService(CaptchaConfig(enabled=True))
            query = SimpleNamespace(
                from_user=SimpleNamespace(id=8001, first_name="Alice"),
                data="vcode_AbCdE_8001",
                answer=AsyncMock(),
                message=SimpleNamespace(delete=AsyncMock()),
            )
            update = SimpleNamespace(
                callback_query=query,
                effective_chat=SimpleNamespace(id=8001),
            )
            bot = SimpleNamespace(send_message=AsyncMock())
            context = SimpleNamespace(
                user_data={"vcode": "AbCdE"},
                bot=bot,
            )

            passed = await enabled_service.handle_vcode_callback(
                update=update,
                context=context,
                success_message="欢迎咨询，请直接说明问题。",
            )
            self.assertTrue(passed)
            self.assertTrue(context.user_data["is_human"])
            self.assertEqual(query.answer.await_count, 1)
            query.answer.assert_awaited_once_with("正确，欢迎。")
            bot.send_message.assert_awaited_once()
            query.message.delete.assert_awaited_once()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
