"""Batch 4 real 3-instance (Bot1 + Bot2 + Bot3) single-process joint integration tests.

Uses ONLY offline test tokens, test admin group IDs, and BaseRequest network stubs.
Never connects to live Telegram production bots or modifies legacy databases.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from telegram.error import InvalidToken
from telegram.ext import ApplicationBuilder, PicklePersistence
from telegram.request import BaseRequest

from kf_bots.bots.bot1 import Bot1Plugin
from kf_bots.bots.bot2 import Bot2Plugin
from kf_bots.bots.bot3 import Bot3Plugin
from kf_bots.bots.registry import list_registered_plugins
from kf_bots.common.config_loader import load_system_config
from kf_bots.common.config_schema import BotInstanceConfig
from kf_bots.manager import BotManager, BotStatus

PROJECT_ROOT = Path(__file__).resolve().parent.parent

TEST_ENV = {
    "BOT1_TOKEN": "111111111:OFFLINE_TEST_TOKEN_BOT1_ONLY",
    "BOT2_TOKEN": "222222222:OFFLINE_TEST_TOKEN_BOT2_ONLY",
    "BOT3_TOKEN": "333333333:OFFLINE_TEST_TOKEN_BOT3_ONLY",
}


def _private_text_update(update_id: int, user_id: int, message_id: int, text: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "date": int(time.time()),
            "chat": {"id": user_id, "type": "private", "first_name": "SharedCustomer"},
            "from": {
                "id": user_id,
                "is_bot": False,
                "first_name": "SharedCustomer",
                "username": "shared_cust",
            },
            "text": text,
        },
    }


def _private_command_update(update_id: int, user_id: int, message_id: int, cmd: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "date": int(time.time()),
            "chat": {"id": user_id, "type": "private", "first_name": "SharedCustomer"},
            "from": {
                "id": user_id,
                "is_bot": False,
                "first_name": "SharedCustomer",
                "username": "shared_cust",
            },
            "text": cmd,
            "entities": [{"offset": 0, "length": len(cmd), "type": "bot_command"}],
        },
    }


def _callback_update(update_id: int, user_id: int, cb_id: str, data: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": cb_id,
            "from": {"id": user_id, "is_bot": False, "first_name": "SharedCustomer"},
            "chat_instance": "ci_joint",
            "data": data,
            "message": {
                "message_id": 88,
                "date": int(time.time()),
                "chat": {"id": user_id, "type": "private"},
                "text": "menu",
            },
        },
    }


def _admin_reply_update(
    update_id: int,
    admin_group_id: int,
    admin_user_id: int,
    message_id: int,
    thread_id: int,
    text: str,
    reply_to_msg_id: int,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "message_thread_id": thread_id,
            "date": int(time.time()),
            "chat": {"id": admin_group_id, "type": "supergroup", "title": f"Group_{admin_group_id}"},
            "from": {"id": admin_user_id, "is_bot": False, "first_name": "Staff"},
            "text": text,
            "reply_to_message": {
                "message_id": reply_to_msg_id,
                "date": int(time.time()),
                "chat": {"id": admin_group_id, "type": "supergroup"},
                "from": {"id": 999, "is_bot": True, "first_name": "Bot"},
                "text": "user msg",
            },
        },
    }


class _OfflineBotRequest(BaseRequest):
    """Per-bot offline Telegram API stub recording every outgoing call."""

    def __init__(
        self,
        *,
        bot_id: str,
        bot_numeric_id: int,
        admin_group_id: int,
        incoming_batches: list[list[dict[str, Any]]],
        topic_id_to_assign: int,
        fail_get_me_invalid_token: bool = False,
    ):
        self.bot_id = bot_id
        self.bot_numeric_id = bot_numeric_id
        self.admin_group_id = admin_group_id
        self.incoming_batches = list(incoming_batches)
        self.topic_id_to_assign = topic_id_to_assign
        self.fail_get_me_invalid_token = fail_get_me_invalid_token
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._msg_seq = 5000

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def do_request(
        self,
        url: str,
        method: str,
        request_data=None,
        read_timeout=None,
        write_timeout=None,
        connect_timeout=None,
        pool_timeout=None,
    ) -> tuple[int, bytes]:
        endpoint = url.rsplit("/", 1)[-1]
        params = dict(request_data.parameters) if request_data else {}
        self.calls.append((endpoint, params))

        if endpoint == "getMe":
            if self.fail_get_me_invalid_token:
                raise InvalidToken(f"Simulated invalid token for {self.bot_id}")
            return 200, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "id": self.bot_numeric_id,
                        "is_bot": True,
                        "first_name": self.bot_id.upper(),
                        "username": f"{self.bot_id}_test_bot",
                    },
                }
            ).encode()

        if endpoint == "deleteWebhook":
            return 200, b'{"ok":true,"result":true}'

        if endpoint == "getUpdates":
            if self.incoming_batches:
                batch = self.incoming_batches.pop(0)
                return 200, json.dumps({"ok": True, "result": batch}).encode()
            await asyncio.sleep(0.05)
            return 200, b'{"ok":true,"result":[]}'

        if endpoint == "getChat":
            cid = int(params["chat_id"])
            if cid < 0:
                return 200, json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "id": cid,
                            "type": "supergroup",
                            "title": f"AdminGroup_{self.bot_id}",
                            "accent_color_id": 0,
                            "max_reaction_count": 11,
                        },
                    }
                ).encode()
            return 200, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "id": cid,
                        "type": "private",
                        "first_name": "SharedCustomer",
                        "accent_color_id": 0,
                        "max_reaction_count": 11,
                    },
                }
            ).encode()

        if endpoint == "createForumTopic":
            return 200, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "message_thread_id": self.topic_id_to_assign,
                        "name": str(params.get("name", "topic")),
                        "icon_color": 7322096,
                    },
                }
            ).encode()

        if endpoint == "getUserProfilePhotos":
            return 200, json.dumps({"ok": True, "result": {"total_count": 0, "photos": []}}).encode()

        if endpoint in ("sendMessage", "sendContact", "copyMessage"):
            self._msg_seq += 1
            if endpoint == "copyMessage":
                return 200, json.dumps({"ok": True, "result": {"message_id": self._msg_seq}}).encode()
            return 200, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "message_id": self._msg_seq,
                        "date": int(time.time()),
                        "chat": {"id": int(params.get("chat_id", 1)), "type": "private"},
                        "text": str(params.get("text", "")),
                    },
                }
            ).encode()

        return 200, b'{"ok":true,"result":true}'


class TestThreeInstancesJointIntegration(unittest.TestCase):
    """Joint single-process test of Bot1 + Bot2 + Bot3 (reusing Bot1 plugin)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_joint3_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        shutil.copytree(PROJECT_ROOT / "config", self.tmp / "config")
        # Speed up test polling intervals inside temp app.yaml
        app_yaml = self.tmp / "config" / "app.yaml"
        txt = app_yaml.read_text(encoding="utf-8")
        txt = txt.replace("idle_poll_seconds: 2.0", "idle_poll_seconds: 0.1")
        txt = txt.replace("drain_timeout_seconds: 15.0", "drain_timeout_seconds: 3.0")
        txt = txt.replace("console_enabled: true", "console_enabled: false")
        app_yaml.write_text(txt, encoding="utf-8")
        # Keep unverified direct-relay flow deterministic for this joint routing test;
        # captcha hold & replay is tested end-to-end in test_captcha_hold_and_global_ban.py.
        filters_yaml = self.tmp / "config" / "common" / "filters.yaml"
        ftxt = filters_yaml.read_text(encoding="utf-8")
        ftxt = ftxt.replace(
            "captcha:\n  # 人机验证：已启用算术题按钮模式 + 扣留首条消息通过后自动补发\n  enabled: true",
            "captcha:\n  # 人机验证：已启用算术题按钮模式 + 扣留首条消息通过后自动补发\n  enabled: false",
        )
        filters_yaml.write_text(ftxt, encoding="utf-8")

    def test_three_bots_run_jointly_isolated_with_bot3_reusing_bot1_plugin(self) -> None:
        async def _run() -> None:
            sys_cfg = load_system_config(
                project_root=self.tmp,
                env_override=TEST_ENV,
                known_plugins=list_registered_plugins(),
            )
            same_user_id = 55555
            spammer_id = 66666
            admin_uid = 1281631753

            # Prepare realistic update scripts for Bot1, Bot2, and Bot3 simultaneously
            bot_requests: dict[str, _OfflineBotRequest] = {
                "bot1": _OfflineBotRequest(
                    bot_id="bot1",
                    bot_numeric_id=111111111,
                    admin_group_id=-1001000000001,
                    topic_id_to_assign=101,
                    incoming_batches=[
                        [
                            _private_command_update(1, same_user_id, 10, "/start"),
                            _private_text_update(2, same_user_id, 11, "✈️ 代理独享版"),
                            _private_text_update(3, spammer_id, 12, "快搜百万广告测试"),
                            _private_text_update(4, same_user_id, 13, "你好"),
                            _private_text_update(5, same_user_id, 14, "你好，我在 Bot1 咨询充值"),
                        ],
                        # Admin replies in Bot1's dedicated group (-1001000000001) quoting copied msg 5006
                        [
                            _admin_reply_update(
                                6, -1001000000001, admin_uid, 9001, 101, "Bot1 客服回复", 5006
                            )
                        ],
                    ],
                ),
                "bot2": _OfflineBotRequest(
                    bot_id="bot2",
                    bot_numeric_id=222222222,
                    admin_group_id=-1001000000002,
                    topic_id_to_assign=202,
                    incoming_batches=[
                        [
                            _private_command_update(1, same_user_id, 20, "/start"),
                            _private_text_update(2, same_user_id, 21, "🌐 官网地址"),
                            _callback_update(3, same_user_id, "cb_b2_team", "proxy_team"),
                            _private_text_update(4, spammer_id, 22, "快搜百万广告测试"),
                            _private_text_update(5, same_user_id, 23, "你好，我在 Bot2 查订单"),
                        ],
                    ],
                ),
                "bot3": _OfflineBotRequest(
                    bot_id="bot3",
                    bot_numeric_id=333333333,
                    admin_group_id=-1001000000003,
                    topic_id_to_assign=303,
                    incoming_batches=[
                        [
                            _private_command_update(1, same_user_id, 30, "/start"),
                            _private_text_update(2, same_user_id, 31, "🌐 官网地址"),
                            _callback_update(3, same_user_id, "cb_b3_team", "proxy_team"),
                            _private_text_update(4, spammer_id, 32, "快搜百万广告测试"),
                            _private_text_update(5, same_user_id, 33, "你好，我在 Bot3 咨询代理"),
                        ],
                    ],
                ),
            }

            built_apps: dict[str, Any] = {}

            def _app_factory(inst: BotInstanceConfig) -> Any:
                inst.data_dir.mkdir(parents=True, exist_ok=True)
                req = bot_requests[inst.id]
                app = (
                    ApplicationBuilder()
                    .token(inst.bot_token)
                    .persistence(PicklePersistence(filepath=str(inst.persistence_path)))
                    .request(req)
                    .get_updates_request(req)
                    .build()
                )
                built_apps[inst.id] = app
                return app

            manager = BotManager(sys_cfg, application_factory=_app_factory)
            await manager.start()

            # Wait until all 3 bots process every scripted update
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                r1 = manager.runners["bot1"]
                r2 = manager.runners["bot2"]
                r3 = manager.runners["bot3"]
                if (
                    r1.queue is not None
                    and r2.queue is not None
                    and r3.queue is not None
                    and r1.queue.get_stats_sync().get("done") == 6
                    and r2.queue.get_stats_sync().get("done") == 5
                    and r3.queue.get_stats_sync().get("done") == 5
                ):
                    break
                await asyncio.sleep(0.05)

            # 1. Verify 3 independent PTB Applications, Tokens, Groups, DBs, Queues, Data dirs
            self.assertEqual(len(built_apps), 3)
            self.assertEqual(len({id(a) for a in built_apps.values()}), 3)
            self.assertEqual(len({a.bot.token for a in built_apps.values()}), 3)

            r1, r2, r3 = manager.runners["bot1"], manager.runners["bot2"], manager.runners["bot3"]
            # Shared single GlobalFilterEngine across all 3 bots
            self.assertIs(r1.filter_engine, manager.filter_engine)
            self.assertIs(r2.filter_engine, manager.filter_engine)
            self.assertIs(r3.filter_engine, manager.filter_engine)

            # Bot1 uses Bot1Plugin, Bot2 uses Bot2Plugin, Bot3 uses Bot3Plugin!
            self.assertIsInstance(r1.runtime.plugin, Bot1Plugin)
            self.assertIsInstance(r2.runtime.plugin, Bot2Plugin)
            self.assertIsInstance(r3.runtime.plugin, Bot3Plugin)
            self.assertIsNot(r1.runtime, r3.runtime)
            self.assertIsNot(r1.db_manager, r3.db_manager)

            # 2. Verify same user_id=55555 got 3 completely independent topics in 3 independent DBs!
            self.assertEqual(r1.ticket_repo.get_user_by_id(same_user_id).message_thread_id, 101)
            self.assertEqual(r2.ticket_repo.get_user_by_id(same_user_id).message_thread_id, 202)
            self.assertEqual(r3.ticket_repo.get_user_by_id(same_user_id).message_thread_id, 303)
            # And spammer_id=66666 was auto-banned globally across all 3 bots
            self.assertTrue(manager.filter_engine.is_user_banned(spammer_id))
            self.assertIsNone(r1.ticket_repo.get_user_by_id(spammer_id))

            # 3. Verify Bot1 (100U/月), Bot2 (tg88.top + 100U/月), Bot3 (tgdomo.com + 80U/月)
            b1_texts = [p.get("text", "") for ep, p in bot_requests["bot1"].calls if ep == "sendMessage"]
            b2_texts = [p.get("text", "") for ep, p in bot_requests["bot2"].calls if ep == "sendMessage"]
            b3_texts = [p.get("text", "") for ep, p in bot_requests["bot3"].calls if ep == "sendMessage"]

            self.assertTrue(any("100U / 月" in t for t in b1_texts))
            self.assertTrue(any("系统提示" in t for t in b1_texts))
            self.assertTrue(any("tg88.top" in t for t in b2_texts))
            self.assertTrue(any("100U / 月" in t for t in b2_texts))
            self.assertTrue(any("tgdomo.com" in t for t in b3_texts))
            self.assertTrue(any("80U / 月" in t for t in b3_texts))

            # 4. Verify each bot forwarded ONLY to its own ADMIN_GROUP_ID (zero cross-group bleed!)
            for bid, expected_gid, expected_tid in [
                ("bot1", -1001000000001, 101),
                ("bot2", -1001000000002, 202),
                ("bot3", -1001000000003, 303),
            ]:
                u2a_copies = [
                    p
                    for ep, p in bot_requests[bid].calls
                    if ep == "copyMessage" and int(p["chat_id"]) < 0
                ]
                # Only the 1 legitimate customer message was copied (ad & greeting & menus were NOT!)
                self.assertEqual(len(u2a_copies), 1, msg=f"{bid} should copy exactly 1 business msg")
                self.assertEqual(int(u2a_copies[0]["chat_id"]), expected_gid)
                self.assertEqual(int(u2a_copies[0]["message_thread_id"]), expected_tid)

            # 5. Verify Bot1 admin reply forwarded back to user 55555 quoting original msg 14
            b1_a2u = [
                p
                for ep, p in bot_requests["bot1"].calls
                if ep == "copyMessage" and int(p["chat_id"]) == same_user_id
            ]
            self.assertEqual(len(b1_a2u), 1)
            self.assertEqual(int(b1_a2u[0]["from_chat_id"]), -1001000000001)
            self.assertEqual(int(b1_a2u[0]["message_id"]), 9001)
            self.assertEqual(
                int(b1_a2u[0]["reply_parameters"]["message_id"]),
                14,
            )

            # 6. Verify all 3 isolated files exist on disk after graceful shutdown
            report = await manager.shutdown(timeout=5.0)
            self.assertEqual(report["bot1"].status, BotStatus.STOPPED)
            self.assertEqual(report["bot2"].status, BotStatus.STOPPED)
            self.assertEqual(report["bot3"].status, BotStatus.STOPPED)

            for bid in ("bot1", "bot2", "bot3"):
                inst = sys_cfg.get_instance(bid)
                self.assertTrue(inst.business_db_path.exists())
                self.assertTrue(inst.durable_inbox_path.exists())
                self.assertTrue(inst.persistence_path.exists())

        asyncio.run(_run())

    def test_one_bot_fatal_failure_does_not_stop_other_two_real_bots(self) -> None:
        async def _run() -> None:
            sys_cfg = load_system_config(
                project_root=self.tmp,
                env_override=TEST_ENV,
                known_plugins=list_registered_plugins(),
            )
            bot_requests = {
                "bot1": _OfflineBotRequest(
                    bot_id="bot1",
                    bot_numeric_id=111111111,
                    admin_group_id=-1001000000001,
                    topic_id_to_assign=101,
                    incoming_batches=[[_private_text_update(1, 66666, 1, "✈️ 代理个人版")]],
                ),
                "bot2": _OfflineBotRequest(
                    bot_id="bot2",
                    bot_numeric_id=222222222,
                    admin_group_id=-1001000000002,
                    topic_id_to_assign=202,
                    incoming_batches=[],
                    fail_get_me_invalid_token=True,  # Fatal failure ONLY on bot2
                ),
                "bot3": _OfflineBotRequest(
                    bot_id="bot3",
                    bot_numeric_id=333333333,
                    admin_group_id=-1001000000003,
                    topic_id_to_assign=303,
                    incoming_batches=[[_private_text_update(1, 66666, 1, "🌐 官网地址")]],
                ),
            }

            def _app_factory(inst: BotInstanceConfig) -> Any:
                inst.data_dir.mkdir(parents=True, exist_ok=True)
                req = bot_requests[inst.id]
                return (
                    ApplicationBuilder()
                    .token(inst.bot_token)
                    .persistence(PicklePersistence(filepath=str(inst.persistence_path)))
                    .request(req)
                    .get_updates_request(req)
                    .build()
                )

            manager = BotManager(sys_cfg, application_factory=_app_factory)
            await manager.start()

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                rep = manager.get_health_report()
                r1, r3 = manager.runners["bot1"], manager.runners["bot3"]
                if (
                    rep["bot2"].status == BotStatus.FAILED_FATAL
                    and rep["bot1"].status == BotStatus.RUNNING
                    and rep["bot3"].status == BotStatus.RUNNING
                    and r1.queue is not None
                    and r3.queue is not None
                    and r1.queue.get_stats_sync().get("done") == 1
                    and r3.queue.get_stats_sync().get("done") == 1
                ):
                    break
                await asyncio.sleep(0.05)

            mid = manager.get_health_report()
            self.assertEqual(mid["bot2"].status, BotStatus.FAILED_FATAL)
            self.assertEqual(mid["bot1"].status, BotStatus.RUNNING)
            self.assertEqual(mid["bot3"].status, BotStatus.RUNNING)

            final = await manager.shutdown(timeout=5.0)
            self.assertEqual(final["bot1"].status, BotStatus.STOPPED)
            self.assertEqual(final["bot2"].status, BotStatus.FAILED_FATAL)
            self.assertEqual(final["bot3"].status, BotStatus.STOPPED)

            remaining = [
                t.get_name()
                for t in asyncio.all_tasks()
                if t.get_name().startswith(("bot-runner:", "bot1:", "bot2:", "bot3:"))
            ]
            self.assertEqual(remaining, [])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
