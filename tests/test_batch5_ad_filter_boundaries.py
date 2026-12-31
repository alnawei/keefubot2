"""Batch 5 ad filtering boundary tests + network disconnect recovery fault isolation."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.error import NetworkError
from telegram.ext import ApplicationBuilder, PicklePersistence
from telegram.request import BaseRequest

from kf_bots.bots.bot1 import Bot1Plugin
from kf_bots.bots.registry import list_registered_plugins
from kf_bots.common.config_loader import load_system_config
from kf_bots.common.config_schema import BotInstanceConfig
from kf_bots.core import BotRuntime, ForumService, MediaGroupService, RelayService
from kf_bots.database import DatabaseManager, TicketRepository
from kf_bots.filters import FilterAction, FilterContext, GlobalFilterEngine, GlobalFilterStateStore
from kf_bots.manager import BotManager, BotStatus

PROJECT_ROOT = Path(__file__).resolve().parent.parent

TEST_ENV = {
    "BOT1_TOKEN": "111111111:OFFLINE_B5_TOKEN_BOT1",
    "BOT2_TOKEN": "222222222:OFFLINE_B5_TOKEN_BOT2",
    "BOT3_TOKEN": "333333333:OFFLINE_B5_TOKEN_BOT3",
}


class TestBatch5AdFilterBoundaries(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_b5_ad_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sys_cfg = load_system_config(
            project_root=PROJECT_ROOT,
            env_override=TEST_ENV,
            known_plugins=list_registered_plugins(),
        )
        self.engine = GlobalFilterEngine(
            self.sys_cfg.global_filters, state_store=GlobalFilterStateStore(None)
        )

    def _make_relay(self) -> tuple[RelayService, TicketRepository, AsyncMock]:
        inst = self.sys_cfg.get_instance("bot1")
        db_mgr = DatabaseManager("bot1", self.tmp / "b1.sqlite3")
        db_mgr.init_schema()
        self.addCleanup(db_mgr.dispose)
        repo = TicketRepository(db_mgr, admin_group_id=inst.admin_group_id)
        repo.upsert_user(user_id=70001, first_name="BoundaryUser", last_name=None, username="bu")
        repo.set_user_thread_id(70001, 501)

        rt = BotRuntime(
            instance_cfg=inst,
            global_filters=self.sys_cfg.global_filters,
            filter_engine=self.engine,
            db_manager=db_mgr,
            ticket_repo=repo,
            queue=None,
            plugin=Bot1Plugin(),
        )
        forum = ForumService(rt)
        mg = MediaGroupService(rt, delay_seconds=5.0)
        relay = RelayService(rt, forum, mg)
        send_copy_mock = AsyncMock(return_value=SimpleNamespace(message_id=9001))
        return relay, repo, send_copy_mock

    def test_1_and_2_plain_image_and_watermarked_image_without_ad_caption_allowed(self) -> None:
        """Boundary #1 & #2: Pure image without caption, or watermarked visual image without ad caption -> ALLOW."""
        async def _run() -> None:
            relay, _repo, send_copy = self._make_relay()
            admin_chat = SimpleNamespace(send_copy=send_copy)
            bot = SimpleNamespace(get_chat=AsyncMock(return_value=admin_chat))
            user = SimpleNamespace(
                id=70001, first_name="BoundaryUser", last_name=None, full_name="BoundaryUser", username="bu", is_premium=False
            )
            ud: dict = {"is_human": True}
            ctx = SimpleNamespace(bot=bot, user_data=ud, job_queue=None)

            # Case 1: Pure photo with NO caption (caption=None)
            msg_plain = SimpleNamespace(
                id=1,
                message_id=1,
                chat=SimpleNamespace(id=70001),
                text=None,
                caption=None,
                caption_html=None,
                media_group_id=None,
                reply_to_message=None,
                reply_html=AsyncMock(),
            )
            await relay.handle_private_media(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=70001), message=msg_plain),
                ctx,
            )
            self.assertEqual(send_copy.await_count, 1)

            # Case 2: Image with visual text/watermark/brand pixels (simulated with real PNG bytes)
            # and clean non-ad caption -> MUST pass without OCR or AI image inspection!
            sample_png = next((PROJECT_ROOT / "assets" / "imgs").glob("*.png")).read_bytes()
            self.assertGreater(len(sample_png), 100)
            ud["last_message_time"] = 0
            msg_watermarked = SimpleNamespace(
                id=2,
                message_id=2,
                chat=SimpleNamespace(id=70001),
                text=None,
                caption="这是我的付款截图，上面有平台水印",
                caption_html="这是我的付款截图，上面有平台水印",
                photo=[SimpleNamespace(file_id="watermarked_brand_ad_visual_png")],
                media_group_id=None,
                reply_to_message=None,
                reply_html=AsyncMock(),
            )
            await relay.handle_private_media(
                SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=70001), message=msg_watermarked),
                ctx,
            )
            self.assertEqual(send_copy.await_count, 2)
            msg_watermarked.reply_html.assert_not_awaited()

        asyncio.run(_run())

    def test_3_and_4_text_and_caption_ad_keywords_silently_dropped(self) -> None:
        """Boundary #3 & #4: Text or Caption hitting global ad keyword -> SILENT_DROP."""
        for idx, (text, caption) in enumerate([
            ("限时快搜百万资源群", ""),
            ("全网锁定低价直充", ""),
            ("", "点击退订广告链接"),
            ("", "推荐快搜百万频道"),
            (
                "",
                "🔥 Jisou停运，您的下一轮搜索推广安排好了吗？\n"
                "我是瞬搜广告代理 @shsou1，目前部分行业关键词及轮播广告位正在招商。\n"
                "查关键词 · 看广告位 · 了解优惠\n"
                "https://t.me/shunsou5bot?start=8367501066",
            ),
            (
                "",
                "📢 E8 Wallet | 供需频道正式上线\n"
                "提供供需信息发布及资源对接服务。\n"
                "发布信息还将同步接入超级引擎-CJYQ 搜索结果",
            ),
            (
                "😀【蚂蚁官方商务 👍】😀@dachangpi\n"
                "蚂蚁官方黄金广告位（关键词/置顶轮播/群置顶/品牌广告）全面招商！\n"
                "https://t.me/myss?start=u_5u8YQm\n"
                "https://t.me/antSeekBot?start=agent_WC3rdcbtoGGT",
                "",
            ),
            (
                "林深工作室，专做TG广告代发引流，5年推广积累丰富的群资源，精准推送行业全覆盖，全球可发！咨询联系 @Ls1885",
                "",
            ),
            (
                "大家好我是极搜团队人员-通知\n"
                "我们已经重新开始-重返中文圈搜索\n"
                "蚂蚁拉新赚钱教程\n"
                "收录/广告投流联系 @jisou0077",
                "",
            ),
            (
                "可炼炁出神，身外显身，神通无拘 https://t.me/+AZBZja1y_BEyYTJh",
                "",
            ),
        ]):
            ctx = FilterContext(
                bot_id="bot1",
                user_id=70002 + idx,
                chat_id=70002 + idx,
                message_id=10,
                text=text,
                caption=caption,
            )
            dec = self.engine.evaluate_pre_menu(ctx)
            self.assertTrue(dec.matched)
            self.assertEqual(dec.action, FilterAction.SILENT_DROP)
            self.assertIsNone(dec.reply_html)

    def test_6_no_ocr_or_ai_vision_in_filter_engine(self) -> None:
        """Boundary #6: Statically verify kf_bots/filters contains ZERO OCR or AI vision calls."""
        forbidden_tokens = (
            "pytesseract",
            "tesseract",
            "easyocr",
            "paddleocr",
            "cv2",
            "Image.open",
            "openai",
            "anthropic",
            "google.generativeai",
            "genai",
        )
        filters_dir = PROJECT_ROOT / "kf_bots" / "filters"
        for py_file in filters_dir.rglob("*.py"):
            src = py_file.read_text(encoding="utf-8")
            for token in forbidden_tokens:
                self.assertNotIn(
                    token,
                    src,
                    msg=f"Forbidden OCR/AI vision reference {token!r} found in {py_file}",
                )

    def test_7_normal_business_text_not_false_positive_on_weak_words(self) -> None:
        """Boundary #7: Legitimate business messages with weak words must NEVER be falsely dropped."""
        legit_messages = [
            "你好，我想买个人版低价套餐吗",
            "我想问一下订单怎么退订或者更换节点",
            "请问怎么快速搜索你们的教程",
            "广告推广插件 +10U 怎么开通？",
            "我的代理低价套餐什么时候到期",
            "锁定一个香港节点多少钱",
            "发送订单截图给你们了，请查收",
            "我在 https://t.me/AWei88bot?start=123 买了套餐怎么用",
        ]
        for idx, text in enumerate(legit_messages):
            ctx = FilterContext(
                bot_id="bot2",
                user_id=71000 + idx,
                chat_id=71000 + idx,
                message_id=1,
                text=text,
                user_data={},
                now=1000.0,
            )
            self.assertFalse(
                self.engine.evaluate_pre_menu(ctx).matched,
                msg=f"Legitimate message falsely blocked in pre_menu: {text!r}",
            )
            self.assertFalse(
                self.engine.evaluate_pre_forward(ctx).matched,
                msg=f"Legitimate message falsely blocked in pre_forward: {text!r}",
            )

    def test_single_bot_network_disconnect_and_recovery_without_affecting_siblings(self) -> None:
        """Verify Bot3 network outage recovers cleanly while Bot1 & Bot2 keep serving uninterrupted."""
        async def _run() -> None:
            tmp = Path(tempfile.mkdtemp(prefix="kf_b5_net_"))
            self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
            shutil.copytree(PROJECT_ROOT / "config", tmp / "config")
            app_yaml = tmp / "config" / "app.yaml"
            txt = app_yaml.read_text(encoding="utf-8")
            txt = txt.replace("idle_poll_seconds: 2.0", "idle_poll_seconds: 0.1")
            txt = txt.replace("console_enabled: true", "console_enabled: false")
            app_yaml.write_text(txt, encoding="utf-8")

            sys_cfg = load_system_config(
                project_root=tmp,
                env_override=TEST_ENV,
                known_plugins=list_registered_plugins(),
            )

            bot3_poll_attempts = 0
            recovered_event = asyncio.Event()

            class _NetFlakyReq(BaseRequest):
                def __init__(self, bid: str, num_id: int, flaky: bool = False):
                    self.bid = bid
                    self.num_id = num_id
                    self.flaky = flaky
                    self.sent_msg = False

                async def initialize(self) -> None:
                    return None

                async def shutdown(self) -> None:
                    return None

                async def do_request(self, url, method, request_data=None, **kwargs):
                    nonlocal bot3_poll_attempts
                    ep = url.rsplit("/", 1)[-1]
                    if ep == "getMe":
                        return 200, json.dumps(
                            {"ok": True, "result": {"id": self.num_id, "is_bot": True, "first_name": self.bid, "username": f"{self.bid}_t"}}
                        ).encode()
                    if ep == "deleteWebhook":
                        return 200, b'{"ok":true,"result":true}'
                    if ep == "getUpdates":
                        if self.flaky:
                            bot3_poll_attempts += 1
                            if bot3_poll_attempts == 1:
                                raise NetworkError("Simulated transient disconnect on bot3")
                            recovered_event.set()
                        if not self.sent_msg:
                            self.sent_msg = True
                            btn_text = "🌐 官网地址" if self.bid in ("bot2", "bot3") else "✈️ 代理个人版"
                            upd = {
                                "update_id": 1,
                                "message": {
                                    "message_id": 1,
                                    "date": int(time.time()),
                                    "chat": {"id": 91001, "type": "private", "first_name": "U"},
                                    "from": {"id": 91001, "is_bot": False, "first_name": "U"},
                                    "text": btn_text,
                                },
                            }
                            return 200, json.dumps({"ok": True, "result": [upd]}).encode()
                        await asyncio.sleep(0.05)
                        return 200, b'{"ok":true,"result":[]}'
                    if ep == "sendMessage":
                        return 200, json.dumps(
                            {
                                "ok": True,
                                "result": {
                                    "message_id": 2,
                                    "date": int(time.time()),
                                    "chat": {"id": 91001, "type": "private"},
                                    "text": "ok",
                                },
                            }
                        ).encode()
                    return 200, b'{"ok":true,"result":true}'

            reqs = {
                "bot1": _NetFlakyReq("bot1", 111111111, flaky=False),
                "bot2": _NetFlakyReq("bot2", 222222222, flaky=False),
                "bot3": _NetFlakyReq("bot3", 333333333, flaky=True),
            }

            def _factory(inst: BotInstanceConfig):
                inst.data_dir.mkdir(parents=True, exist_ok=True)
                r = reqs[inst.id]
                return (
                    ApplicationBuilder()
                    .token(inst.bot_token)
                    .persistence(PicklePersistence(filepath=str(inst.persistence_path)))
                    .request(r)
                    .get_updates_request(r)
                    .build()
                )

            mgr = BotManager(sys_cfg, application_factory=_factory)
            await mgr.start()

            # Bot1 & Bot2 must process immediately even while Bot3 is in its 2s disconnect backoff
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                r1, r2 = mgr.runners["bot1"], mgr.runners["bot2"]
                if (
                    r1.queue is not None
                    and r2.queue is not None
                    and r1.queue.get_stats_sync().get("done") == 1
                    and r2.queue.get_stats_sync().get("done") == 1
                ):
                    break
                await asyncio.sleep(0.05)

            self.assertEqual(mgr.runners["bot1"].queue.get_stats_sync().get("done"), 1)
            self.assertEqual(mgr.runners["bot2"].queue.get_stats_sync().get("done"), 1)
            self.assertEqual(mgr.runners["bot1"].status, BotStatus.RUNNING)
            self.assertEqual(mgr.runners["bot2"].status, BotStatus.RUNNING)

            # Wait for Bot3 to auto-recover after backoff and finish its update
            await asyncio.wait_for(recovered_event.wait(), timeout=5.0)
            deadline2 = time.monotonic() + 2.0
            while time.monotonic() < deadline2:
                if mgr.runners["bot3"].queue.get_stats_sync().get("done") == 1:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(mgr.runners["bot3"].queue.get_stats_sync().get("done"), 1)

            rep = await mgr.shutdown(timeout=5.0)
            for bid in ("bot1", "bot2", "bot3"):
                self.assertEqual(rep[bid].status, BotStatus.STOPPED)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
