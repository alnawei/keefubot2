"""Batch 4 byte-for-byte legacy parity and full business feature regression tests."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram import Update
from telegram.ext import ApplicationBuilder, PicklePersistence
from telegram.request import BaseRequest

from kf_bots.bots.bot1 import Bot1Plugin
from kf_bots.bots.bot1.content import BOT1_MENU_REPLIES, BOT1_START_KEYBOARD_LAYOUT
from kf_bots.bots.bot2 import Bot2Plugin
from kf_bots.bots.bot2.content import (
    BOT2_CALLBACK_REPLIES,
    BOT2_PLAIN_MENU_REPLIES,
    BOT2_PROXY_HUB_HTML,
    BOT2_START_KEYBOARD_LAYOUT,
    BOT2_WEBSITE_HTML,
)
from kf_bots.bots.bot3 import Bot3Plugin
from kf_bots.bots.bot3.content import (
    BOT3_CALLBACK_REPLIES,
    BOT3_PLAIN_MENU_REPLIES,
    BOT3_PROXY_HUB_HTML,
    BOT3_START_KEYBOARD_LAYOUT,
    BOT3_WEBSITE_HTML,
)
from kf_bots.bots.registry import create_plugin, list_registered_plugins
from kf_bots.common.config_loader import load_system_config
from kf_bots.common.config_schema import CaptchaConfig
from kf_bots.core import BotRuntime, ForumService, MediaGroupService, RelayService, register_core_handlers
from kf_bots.database import DatabaseManager, TicketRepository
from kf_bots.filters import GlobalFilterEngine

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestBotPluginsByteForByteParity(unittest.TestCase):
    """Verify Bot1/Bot2 menus, pricing, copy, callbacks, and strict plugin independence."""

    def test_bot1_menu_replies_match_legacy_main1_verbatim(self) -> None:
        expected_buttons = {
            "✈️ 代理个人版",
            "✈️ 代理独享版",
            "✨ 代开飞机会员",
            "🆙 飞机账号",
            "🌍 全球VPN定制",
            "🔰 实名人脸",
        }
        self.assertEqual(set(BOT1_MENU_REPLIES.keys()), expected_buttons)
        self.assertIn("50G    15U", BOT1_MENU_REPLIES["✈️ 代理个人版"])
        self.assertIn("3000G  300U", BOT1_MENU_REPLIES["✈️ 代理个人版"])
        # Bot1 exclusive proxy price is 100U / 月
        self.assertIn("<code>100U / 月</code>", BOT1_MENU_REPLIES["✈️ 代理独享版"])
        self.assertIn("<code>25U</code>", BOT1_MENU_REPLIES["✨ 代开飞机会员"])
        self.assertIn("<code>10U</code>", BOT1_MENU_REPLIES["🆙 飞机账号"])
        self.assertIn("<code>60U / 月</code>", BOT1_MENU_REPLIES["🌍 全球VPN定制"])
        self.assertIn("<code>80U</code>", BOT1_MENU_REPLIES["🔰 实名人脸"])

    def test_bot2_and_bot3_menus_and_callbacks_match_real_configs(self) -> None:
        # Bot2: tg88.top + TGdaili12/175 + @AlinVPNbot + 100U/月
        self.assertIn("https://tg88.top/?code=YT0yJmI9Mg%3D%3D", BOT2_WEBSITE_HTML)
        self.assertIn("https://t.me/TGdaili12/175", BOT2_WEBSITE_HTML)
        self.assertIn("Telegram 官方内置专用代理", BOT2_PROXY_HUB_HTML)
        self.assertEqual(
            set(BOT2_PLAIN_MENU_REPLIES.keys()),
            {"✨ 代开飞机会员", "🆙 飞机账号", "🌍 全球VPN定制", "🔰 实名人脸"},
        )
        self.assertEqual(
            set(BOT2_CALLBACK_REPLIES.keys()),
            {"site_help", "order_help", "proxy_personal", "proxy_team"},
        )
        self.assertIn("<code>100U / 月</code>", BOT2_CALLBACK_REPLIES["proxy_team"])

        # Bot3: tgdomo.com + JiedianSsr/224 + @DomoFaKaBot + 80U/月
        self.assertIn("https://tgdomo.com?code=YT0zJmI9Mw%3D%3D", BOT3_WEBSITE_HTML)
        self.assertIn("https://t.me/JiedianSsr/224 ", BOT3_WEBSITE_HTML)
        self.assertIn("Telegram 官方内置专用代理", BOT3_PROXY_HUB_HTML)
        self.assertEqual(
            set(BOT3_PLAIN_MENU_REPLIES.keys()),
            {"✨ 代开飞机会员", "🆙 飞机账号", "🌍 全球VPN定制", "🔰 实名人脸"},
        )
        self.assertEqual(
            set(BOT3_CALLBACK_REPLIES.keys()),
            {"site_help", "order_help", "proxy_personal", "proxy_team"},
        )
        self.assertIn("<code>80U / 月</code>", BOT3_CALLBACK_REPLIES["proxy_team"])

    def test_bot1_bot2_bot3_plugins_strictly_independent(self) -> None:
        async def _run() -> None:
            self.assertEqual(list_registered_plugins(), ("bot1", "bot2", "bot3"))
            p1 = create_plugin("bot1")
            p2 = create_plugin("bot2")
            p3 = create_plugin("bot3")
            self.assertIsInstance(p1, Bot1Plugin)
            self.assertIsInstance(p2, Bot2Plugin)
            self.assertIsInstance(p3, Bot3Plugin)

            # Bot1 keyboard vs Bot2/Bot3 keyboard
            kb1 = p1.build_start_keyboard(None)  # type: ignore[arg-type]
            kb2 = p2.build_start_keyboard(None)  # type: ignore[arg-type]
            kb3 = p3.build_start_keyboard(None)  # type: ignore[arg-type]
            labels1 = tuple(tuple(btn.text for btn in row) for row in kb1.keyboard)
            labels2 = tuple(tuple(btn.text for btn in row) for row in kb2.keyboard)
            labels3 = tuple(tuple(btn.text for btn in row) for row in kb3.keyboard)
            self.assertEqual(labels1, BOT1_START_KEYBOARD_LAYOUT)
            self.assertEqual(labels2, BOT2_START_KEYBOARD_LAYOUT)
            self.assertEqual(labels3, BOT3_START_KEYBOARD_LAYOUT)

            # Bot1 personal proxy includes @AWei88bot buy button
            msg_b1_p = SimpleNamespace(text="✈️ 代理个人版", reply_html=AsyncMock())
            self.assertTrue(await p1.handle_private_text(SimpleNamespace(message=msg_b1_p), None, None))  # type: ignore[arg-type]
            _, b1_kw = msg_b1_p.reply_html.call_args
            self.assertEqual(b1_kw["reply_markup"].inline_keyboard[0][0].url, "https://t.me/AWei88bot")

            # Bot1 MUST NOT swallow Bot2/Bot3-only button "🌐 官网地址"
            msg_web = SimpleNamespace(text="🌐 官网地址", reply_html=AsyncMock())
            self.assertFalse(await p1.handle_private_text(SimpleNamespace(message=msg_web), None, None))  # type: ignore[arg-type]
            msg_web.reply_html.assert_not_awaited()

            # Bot2 handles "🌐 官网地址" pointing to https://tg88.top
            self.assertTrue(await p2.handle_private_text(SimpleNamespace(message=msg_web), None, None))  # type: ignore[arg-type]
            _, kw2 = msg_web.reply_html.call_args
            self.assertTrue(kw2["disable_web_page_preview"])
            self.assertEqual(kw2["reply_markup"].inline_keyboard[0][0].url, "https://tg88.top")

            # Bot3 handles "🌐 官网地址" pointing to https://tgdomo.com
            msg_web3 = SimpleNamespace(text="🌐 官网地址", reply_html=AsyncMock())
            self.assertTrue(await p3.handle_private_text(SimpleNamespace(message=msg_web3), None, None))  # type: ignore[arg-type]
            _, kw3 = msg_web3.reply_html.call_args
            self.assertTrue(kw3["disable_web_page_preview"])
            self.assertEqual(kw3["reply_markup"].inline_keyboard[0][0].url, "https://tgdomo.com")

            # Bot2 vs Bot3 site_help / proxy_personal purchase URLs strictly isolated
            q2 = SimpleNamespace(data="proxy_personal", answer=AsyncMock(), message=SimpleNamespace(reply_html=AsyncMock()))
            await p2.handle_inline_callback(SimpleNamespace(callback_query=q2), None)
            self.assertEqual(q2.message.reply_html.call_args.kwargs["reply_markup"].inline_keyboard[0][0].url, "https://t.me/AlinVPNbot")

            q3 = SimpleNamespace(data="proxy_personal", answer=AsyncMock(), message=SimpleNamespace(reply_html=AsyncMock()))
            await p3.handle_inline_callback(SimpleNamespace(callback_query=q3), None)
            self.assertEqual(q3.message.reply_html.call_args.kwargs["reply_markup"].inline_keyboard[0][0].url, "https://t.me/DomoFaKaBot")

        asyncio.run(_run())

    def test_bot2_callbacks_and_core_vcode_do_not_conflict_on_real_ptb_app(self) -> None:
        async def _run() -> None:
            tmp = Path(tempfile.mkdtemp(prefix="kf_cb_parity_"))
            self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)

            sys_cfg = load_system_config(
                project_root=PROJECT_ROOT,
                env_override={
                    "BOT1_TOKEN": "111111111:AAABBBCCC_BOT1_TOKEN",
                    "BOT2_TOKEN": "222222222:AAABBBCCC_BOT2_TOKEN",
                    "BOT3_TOKEN": "333333333:AAABBBCCC_BOT3_TOKEN",
                },
            )
            inst2 = sys_cfg.get_instance("bot2")
            db_mgr = DatabaseManager("bot2", tmp / "bot2.sqlite3")
            db_mgr.init_schema()
            self.addCleanup(db_mgr.dispose)
            repo = TicketRepository(db_mgr, admin_group_id=inst2.admin_group_id)

            # Enable captcha in a test copy of GlobalFiltersConfig to verify vcode_ callback routing
            filters_with_captcha = GlobalFilterEngine(
                sys_cfg.global_filters.__class__(
                    blacklist=sys_cfg.global_filters.blacklist,
                    ad_filter=sys_cfg.global_filters.ad_filter,
                    sensitive_word=sys_cfg.global_filters.sensitive_word,
                    spam_filter=sys_cfg.global_filters.spam_filter,
                    greeting_guard=sys_cfg.global_filters.greeting_guard,
                    rate_limit=sys_cfg.global_filters.rate_limit,
                    captcha=CaptchaConfig(enabled=True, imgs_dir=PROJECT_ROOT / "assets" / "imgs"),
                )
            )

            runtime = BotRuntime(
                instance_cfg=inst2,
                global_filters=filters_with_captcha.cfg,
                filter_engine=filters_with_captcha,
                db_manager=db_mgr,
                ticket_repo=repo,
                queue=None,
                plugin=Bot2Plugin(),
            )

            api_calls: list[tuple[str, dict]] = []

            class _StubReq(BaseRequest):
                async def initialize(self) -> None:
                    return None

                async def shutdown(self) -> None:
                    return None

                async def do_request(self, url, method, request_data=None, **kwargs):
                    import json

                    endpoint = url.rsplit("/", 1)[-1]
                    params = dict(request_data.parameters) if request_data else {}
                    api_calls.append((endpoint, params))
                    if endpoint == "getMe":
                        return 200, json.dumps(
                            {"ok": True, "result": {"id": 222222222, "is_bot": True, "first_name": "Bot2", "username": "bot2_test"}}
                        ).encode()
                    if endpoint == "sendMessage":
                        return 200, json.dumps(
                            {
                                "ok": True,
                                "result": {
                                    "message_id": 999,
                                    "date": 1700000000,
                                    "chat": {"id": int(params.get("chat_id", 1)), "type": "private"},
                                    "text": str(params.get("text", "")),
                                },
                            }
                        ).encode()
                    return 200, b'{"ok":true,"result":true}'

            req = _StubReq()
            app = (
                ApplicationBuilder()
                .token(inst2.bot_token)
                .persistence(PicklePersistence(filepath=str(tmp / "bot2.pickle")))
                .request(req)
                .build()
            )
            register_core_handlers(app, runtime)
            await app.initialize()
            try:
                # 1. Test vcode_ callback -> EXACTLY ONE answerCallbackQuery (no double-answer bug!)
                app.user_data[42001]["vcode"] = "AbCdE"
                vcode_upd = Update.de_json(
                    {
                        "update_id": 1,
                        "callback_query": {
                            "id": "cb_vcode_1",
                            "from": {"id": 42001, "is_bot": False, "first_name": "Tester"},
                            "chat_instance": "ci1",
                            "data": "vcode_AbCdE_42001",
                            "message": {
                                "message_id": 50,
                                "date": 1700000000,
                                "chat": {"id": 42001, "type": "private"},
                                "text": "captcha",
                            },
                        },
                    },
                    app.bot,
                )
                api_calls.clear()
                await app.process_update(vcode_upd)

                answers = [c for c in api_calls if c[0] == "answerCallbackQuery"]
                self.assertEqual(len(answers), 1, msg="vcode_ callback MUST call answerCallbackQuery exactly once")
                self.assertEqual(answers[0][1].get("text"), "正确，欢迎。")
                self.assertTrue(app.user_data[42001]["is_human"])
                sent_msgs = [c[1]["text"] for c in api_calls if c[0] == "sendMessage"]
                self.assertTrue(any("【售后必读】" in txt for txt in sent_msgs))

                # 2. Test all 4 Bot2 business callbacks
                for cb_name, expected_snippet in [
                    ("site_help", "使用谷歌浏览器"),
                    ("order_help", "如何查询订单"),
                    ("proxy_personal", "飞机代理个人版"),
                    ("proxy_team", "100U / 月"),
                ]:
                    api_calls.clear()
                    cb_upd = Update.de_json(
                        {
                            "update_id": 10,
                            "callback_query": {
                                "id": f"cb_{cb_name}",
                                "from": {"id": 42001, "is_bot": False, "first_name": "Tester"},
                                "chat_instance": "ci1",
                                "data": cb_name,
                                "message": {
                                    "message_id": 51,
                                    "date": 1700000000,
                                    "chat": {"id": 42001, "type": "private"},
                                    "text": "menu",
                                },
                            },
                        },
                        app.bot,
                    )
                    await app.process_update(cb_upd)
                    answers = [c for c in api_calls if c[0] == "answerCallbackQuery"]
                    self.assertEqual(len(answers), 1)
                    sent_msgs = [c[1]["text"] for c in api_calls if c[0] == "sendMessage"]
                    self.assertTrue(
                        any(expected_snippet in txt for txt in sent_msgs),
                        msg=f"Callback {cb_name} did not send expected content",
                    )
            finally:
                await app.shutdown()

        asyncio.run(_run())

    def test_private_photo_document_and_video_forwarding(self) -> None:
        async def _run() -> None:
            tmp = Path(tempfile.mkdtemp(prefix="kf_media_types_"))
            self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)

            sys_cfg = load_system_config(
                project_root=PROJECT_ROOT,
                env_override={
                    "BOT1_TOKEN": "111111111:AAABBBCCC_BOT1_TOKEN",
                    "BOT2_TOKEN": "222222222:AAABBBCCC_BOT2_TOKEN",
                    "BOT3_TOKEN": "333333333:AAABBBCCC_BOT3_TOKEN",
                },
            )
            inst = sys_cfg.get_instance("bot1")
            db_mgr = DatabaseManager("bot1", tmp / "bot1.sqlite3")
            db_mgr.init_schema()
            self.addCleanup(db_mgr.dispose)
            repo = TicketRepository(db_mgr, admin_group_id=inst.admin_group_id)

            runtime = BotRuntime(
                instance_cfg=inst,
                global_filters=sys_cfg.global_filters,
                filter_engine=GlobalFilterEngine(sys_cfg.global_filters),
                db_manager=db_mgr,
                ticket_repo=repo,
                queue=None,
                plugin=Bot1Plugin(),
            )
            forum = ForumService(runtime)
            mg = MediaGroupService(runtime, delay_seconds=5.0)
            relay = RelayService(runtime, forum, mg)

            user = SimpleNamespace(
                id=81001, first_name="MediaUser", last_name=None, full_name="MediaUser", username="mu", is_premium=False
            )
            repo.upsert_user(user_id=81001, first_name="MediaUser", last_name=None, username="mu")
            repo.set_user_thread_id(81001, 901)

            copied: list[tuple[int, int, int]] = []

            class _FakeAdminChat:
                async def send_copy(self, from_chat_id: int, message_id: int, **kwargs):
                    copied.append((from_chat_id, message_id, kwargs["message_thread_id"]))
                    return SimpleNamespace(message_id=5000 + message_id)

            bot = SimpleNamespace(get_chat=AsyncMock(return_value=_FakeAdminChat()))
            ud: dict = {"is_human": True}
            ctx = SimpleNamespace(bot=bot, user_data=ud, job_queue=None)

            # Photo, Document (file), and Video messages each forward cleanly with message maps saved
            for idx, kind in enumerate(("photo", "document", "video"), start=1):
                ud["last_message_time"] = 0  # avoid 5s sleep between media type checks
                msg = SimpleNamespace(
                    id=idx,
                    message_id=idx,
                    chat=SimpleNamespace(id=81001),
                    text=None,
                    caption=f"正常{kind}附件",
                    caption_html=f"正常{kind}附件",
                    media_group_id=None,
                    reply_to_message=None,
                    reply_html=AsyncMock(),
                )
                upd = SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=81001), message=msg)
                await relay.handle_private_media(upd, ctx)

            self.assertEqual(copied, [(81001, 1, 901), (81001, 2, 901), (81001, 3, 901)])
            self.assertEqual(repo.list_user_message_ids(81001), [1, 2, 3])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
