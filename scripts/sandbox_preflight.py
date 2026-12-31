"""Pre-flight connectivity & real admin permission checker for live Telegram SANDBOX testing.

Usage (ONLY with dedicated sandbox test tokens & test admin groups):
    .venv/bin/python scripts/sandbox_preflight.py --project-root .
    # Optional active write probe (creates & deletes a temporary test topic + test message):
    .venv/bin/python scripts/sandbox_preflight.py --project-root . --active-write-test

Checks for EVERY enabled bot:
1. Full config validation (unique tokens, unique admin_group_ids, global-only filters.yaml).
2. Rejects placeholder tokens (REPLACE_WITH_* / xxxx).
3. getMe() -> validates Bot Token identity.
4. getChat(admin_group_id) -> verifies supergroup type AND is_forum=True.
5. getChatMember(admin_group_id, me.id) -> verifies real administrator/creator status AND:
   - can_manage_topics=True (required to create/delete forum topics)
   - can_delete_messages=True (required for /clear)
   - can send messages (not restricted with can_send_messages=False)
6. Optional --active-write-test -> actually calls create_forum_topic, send_message,
   delete_message, and delete_forum_topic in the sandbox test group to prove write capability.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from telegram import Bot

from kf_bots.bots.registry import list_registered_plugins
from kf_bots.common.config_loader import ConfigValidationError, load_system_config


@dataclass(frozen=True)
class BotPreflightResult:
    bot_id: str
    ok: bool
    username: Optional[str]
    admin_group_id: int
    group_title: Optional[str]
    is_forum: bool
    member_status: Optional[str]
    can_manage_topics: bool
    can_delete_messages: bool
    can_send_messages: bool
    active_write_verified: bool
    errors: tuple[str, ...]

    def format_line(self) -> str:
        if self.ok:
            return (
                f"[{self.bot_id}] PASS: @{self.username} -> group={self.group_title!r} "
                f"(id={self.admin_group_id}, is_forum={self.is_forum}, "
                f"status={self.member_status}, can_manage_topics={self.can_manage_topics}, "
                f"can_delete_messages={self.can_delete_messages}, "
                f"can_send_messages={self.can_send_messages}, "
                f"active_write_verified={self.active_write_verified})"
            )
        return (
            f"[{self.bot_id}] FAIL (group={self.admin_group_id}): "
            + " | ".join(self.errors)
        )


def _check_admin_permissions(member: Any, chat: Any) -> tuple[bool, bool, bool, list[str]]:
    """Verify actual group administrator rights required by keefufuboot."""
    errors: list[str] = []
    status = str(getattr(member, "status", "") or "").lower()

    if status == "creator":
        return True, True, True, errors

    if status != "administrator":
        errors.append(
            f"Bot 不是群组管理员（当前角色 status={status!r}），无法管理工单话题与消息"
        )
        return False, False, False, errors

    can_manage_topics = bool(getattr(member, "can_manage_topics", False))
    can_delete_messages = bool(getattr(member, "can_delete_messages", False))

    # In supergroups, administrators can send messages unless explicitly restricted;
    # channel-style can_post_messages is only None for supergroups and bool for channels.
    can_post_attr = getattr(member, "can_post_messages", None)
    can_send_attr = getattr(member, "can_send_messages", None)
    if can_send_attr is False or can_post_attr is False:
        can_send_messages = False
    else:
        can_send_messages = True

    if not can_manage_topics:
        errors.append("缺少管理员权限: can_manage_topics=False（无法创建/关闭/删除 Forum Topic 工单）")
    if not can_delete_messages:
        errors.append("缺少管理员权限: can_delete_messages=False（无法执行 /clear 清理消息）")
    if not can_send_messages:
        errors.append("缺少发送消息权限: can_send_messages=False")

    return can_manage_topics, can_delete_messages, can_send_messages, errors


async def probe_bot_permissions(
    *,
    bot_id: str,
    token: str,
    admin_group_id: int,
    active_write_test: bool = False,
    bot_factory: Callable[[str], Any] | None = None,
) -> BotPreflightResult:
    bot = bot_factory(token) if bot_factory is not None else Bot(token=token)
    errors: list[str] = []
    username: Optional[str] = None
    group_title: Optional[str] = None
    is_forum = False
    member_status: Optional[str] = None
    can_manage_topics = False
    can_delete_messages = False
    can_send_messages = False
    active_write_verified = False

    try:
        await bot.initialize()
        me = await bot.get_me()
        username = getattr(me, "username", None)

        chat = await bot.get_chat(admin_group_id)
        group_title = getattr(chat, "title", None)
        chat_type = str(getattr(chat, "type", "") or "").lower()
        is_forum = bool(getattr(chat, "is_forum", False))

        if chat_type != "supergroup":
            errors.append(
                f"目标管理群类型必须为 supergroup（当前 type={chat_type!r}）"
            )
        if not is_forum:
            errors.append(
                "目标管理群未开启话题功能（is_forum=False），无法创建工单 Forum Topic"
            )

        member = await bot.get_chat_member(admin_group_id, me.id)
        member_status = str(getattr(member, "status", "") or "").lower()
        (
            can_manage_topics,
            can_delete_messages,
            can_send_messages,
            perm_errors,
        ) = _check_admin_permissions(member, chat)
        errors.extend(perm_errors)

        if active_write_test and not errors:
            probe_thread_id: Optional[int] = None
            try:
                topic = await bot.create_forum_topic(
                    admin_group_id,
                    name=f"[preflight-check-{bot_id}]",
                )
                probe_thread_id = int(topic.message_thread_id)
                sent = await bot.send_message(
                    admin_group_id,
                    f"preflight write test ({bot_id})",
                    message_thread_id=probe_thread_id,
                )
                try:
                    await bot.delete_message(admin_group_id, sent.message_id)
                except Exception:
                    pass
                active_write_verified = True
            except Exception as exc:
                errors.append(
                    f"实测创建话题/发消息失败（权限或群配置异常）: {exc!r}"
                )
            finally:
                if probe_thread_id is not None:
                    try:
                        await bot.delete_forum_topic(admin_group_id, probe_thread_id)
                    except Exception as cleanup_exc:
                        errors.append(
                            f"清理预检测试话题失败 (thread_id={probe_thread_id}): {cleanup_exc!r}"
                        )
    except Exception as exc:
        errors.append(f"Telegram API 预检调用失败: {exc!r}")
    finally:
        try:
            await bot.shutdown()
        except Exception:
            pass

    return BotPreflightResult(
        bot_id=bot_id,
        ok=len(errors) == 0,
        username=username,
        admin_group_id=admin_group_id,
        group_title=group_title,
        is_forum=is_forum,
        member_status=member_status,
        can_manage_topics=can_manage_topics,
        can_delete_messages=can_delete_messages,
        can_send_messages=can_send_messages,
        active_write_verified=active_write_verified,
        errors=tuple(errors),
    )


async def _run_preflight(
    project_root: Path,
    config_dir: str | None,
    *,
    active_write_test: bool = False,
) -> int:
    try:
        cfg = load_system_config(
            project_root=project_root,
            config_dir=config_dir,
            known_plugins=list_registered_plugins(),
        )
    except ConfigValidationError as exc:
        print(f"[PREFLIGHT CONFIG ERROR] {exc}", file=sys.stderr)
        return 2

    all_ok = True
    for inst in cfg.instances:
        if "REPLACE_WITH" in inst.bot_token or "xxxx" in inst.bot_token:
            print(
                f"[{inst.id}] FAIL: {inst.token_env} 仍为示例占位 Token，请替换为测试 Bot Token",
                file=sys.stderr,
            )
            all_ok = False
            continue
        res = await probe_bot_permissions(
            bot_id=inst.id,
            token=inst.bot_token,
            admin_group_id=inst.admin_group_id,
            active_write_test=active_write_test,
        )
        print(res.format_line(), file=sys.stdout if res.ok else sys.stderr)
        if not res.ok:
            all_ok = False

    return 0 if all_ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live Telegram sandbox preflight & permission checker")
    parser.add_argument("--project-root", default=".")
    parser.add_argument("--config-dir", default=None)
    parser.add_argument(
        "--active-write-test",
        action="store_true",
        help="Actively create & delete a temporary topic + message in each sandbox test group",
    )
    args = parser.parse_args(argv)
    return asyncio.run(
        _run_preflight(
            Path(args.project_root).resolve(),
            args.config_dir,
            active_write_test=args.active_write_test,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
