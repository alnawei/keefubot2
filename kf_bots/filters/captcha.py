"""Human verification (captcha) service with math quiz + message hold/replay + legacy image mode."""

from __future__ import annotations

import logging
import os
import random
import time
from string import ascii_letters as letters
from typing import Any, Awaitable, Callable

from kf_bots.common.config_schema import CaptchaConfig
from kf_bots.common.jobs import delete_message_later

log = logging.getLogger(__name__)

ReplayCallback = Callable[[Any, Any], Awaitable[int]]


def generate_math_challenge() -> tuple[str, str, list[str]]:
    """Generate a simple 3-term arithmetic quiz with answer in [0, 20] and 4 unique options.

    Returns (expression_text, answer_str, shuffled_options).
    """
    for _ in range(100):
        a = random.randint(2, 15)
        b = random.randint(1, 10)
        c = random.randint(1, 9)
        op1 = random.choice(("+", "-"))
        op2 = random.choice(("+", "-"))
        mid = a + b if op1 == "+" else a - b
        if mid < 0:
            continue
        ans = mid + c if op2 == "+" else mid - c
        if 0 <= ans <= 20:
            expr = f"{a} {op1} {b} {op2} {c} = ?"
            break
    else:
        a, b = random.randint(2, 9), random.randint(1, 9)
        ans = a + b
        expr = f"{a} + {b} = ?"

    pool = [n for n in range(max(0, ans - 6), min(20, ans + 6) + 1) if n != ans]
    distractors = random.sample(pool, k=3)
    options = [str(ans)] + [str(d) for d in distractors]
    random.shuffle(options)
    return expr, str(ans), options


class CaptchaService:
    """Human verification gate supporting math quiz buttons (default) and legacy image mode.

    When enabled:
    - Unverified users' incoming messages (text/media/albums) are held in per-bot
      context.user_data['held_messages'] (up to hold_max_messages, 24h TTL).
    - Only one active prompt is sent per verification cycle (no prompt storm on albums).
    - Wrong answers in math mode refresh a new question up to max_attempts (default 3)
      before entering cooldown (mute_seconds).
    - On verification success, all held messages are automatically replayed in order.
    """

    def __init__(self, cfg: CaptchaConfig):
        self.cfg = cfg

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled

    def hold_message(
        self,
        *,
        message: Any,
        user_data: dict[str, Any],
        now: float,
    ) -> list[dict[str, Any]]:
        """Persist incoming unverified message metadata for post-verification replay."""
        held = user_data.get("held_messages")
        if not isinstance(held, list):
            held = []

        ttl = float(self.cfg.hold_ttl_seconds)
        held = [
            item
            for item in held
            if isinstance(item, dict) and (now - float(item.get("ts", 0))) <= ttl
        ]

        msg_id = int(message.message_id)
        if not any(int(item.get("message_id", -1)) == msg_id for item in held):
            if len(held) < self.cfg.hold_max_messages:
                reply_msg = getattr(message, "reply_to_message", None)
                held.append(
                    {
                        "chat_id": int(message.chat.id),
                        "message_id": msg_id,
                        "media_group_id": (
                            str(message.media_group_id)
                            if getattr(message, "media_group_id", None)
                            else None
                        ),
                        "caption_html": getattr(message, "caption_html", None),
                        "reply_to_message_id": (
                            int(reply_msg.message_id) if reply_msg is not None else None
                        ),
                        "ts": now,
                    }
                )

        user_data["held_messages"] = held
        return held

    def pop_valid_held_messages(
        self, user_data: dict[str, Any], *, now: float | None = None
    ) -> list[dict[str, Any]]:
        """Pop and return non-expired held messages in original arrival order."""
        current_ts = now if now is not None else time.time()
        raw = user_data.pop("held_messages", None)
        if not isinstance(raw, list):
            return []
        ttl = float(self.cfg.hold_ttl_seconds)
        return [
            item
            for item in raw
            if isinstance(item, dict) and (current_ts - float(item.get("ts", 0))) <= ttl
        ]

    def _build_math_prompt(
        self, *, user_id: int, first_name: str, expr: str, options: list[str]
    ) -> tuple[str, Any]:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from telegram.helpers import mention_html

        buttons = [
            InlineKeyboardButton(opt, callback_data=f"vcode_{opt}_{user_id}")
            for opt in options
        ]
        text = (
            f"🛡️ <b>人机验证</b>\n\n"
            f"{mention_html(user_id, first_name)} 您好，您的消息已暂存。\n"
            f"请点击下方按钮选择正确答案，验证通过后将<b>自动转发</b>给客服：\n\n"
            f"🧮 <code>{expr}</code>"
        )
        return text, InlineKeyboardMarkup([buttons])

    async def ensure_human(
        self,
        *,
        bot_id: str,
        update: Any,
        context: Any,
        is_admin: bool = False,
        now: float | None = None,
    ) -> bool:
        """Return True if captcha is disabled/admin/already verified; else hold & challenge."""
        if not self.cfg.enabled or is_admin:
            return True

        user = update.effective_user
        user_data = context.user_data
        if user_data.get("is_human", False):
            return True

        current_ts = now if now is not None else time.time()
        last_err = float(user_data.get("is_human_error_time", 0) or 0)
        if last_err > current_ts - self.cfg.mute_seconds:
            remaining = max(1, int(self.cfg.mute_seconds - (current_ts - last_err)))
            await update.message.reply_html(
                f"你回答错误次数过多，已被暂时禁言，请 {remaining} 秒后再试。"
            )
            return False

        # Hold incoming message so normal users never have to retype after verifying
        if getattr(update, "message", None) is not None:
            self.hold_message(message=update.message, user_data=user_data, now=current_ts)

        # Avoid sending duplicate captcha prompts if one is already active (e.g. album burst)
        active_prompt_ts = float(user_data.get("vcode_prompt_ts", 0) or 0)
        if (
            user_data.get("vcode")
            and active_prompt_ts > 0
            and (current_ts - active_prompt_ts) < self.cfg.prompt_ttl_seconds
        ):
            return False

        if self.cfg.mode == "image":
            return await self._send_image_challenge(
                bot_id=bot_id,
                update=update,
                context=context,
                current_ts=current_ts,
            )

        expr, answer, options = generate_math_challenge()
        text, reply_markup = self._build_math_prompt(
            user_id=user.id,
            first_name=user.first_name or "用户",
            expr=expr,
            options=options,
        )
        sent = await update.message.reply_html(text, reply_markup=reply_markup)
        user_data["vcode"] = answer
        user_data["vcode_prompt_ts"] = current_ts
        user_data["vcode_fail_count"] = 0
        await delete_message_later(
            bot_id,
            self.cfg.auto_delete_seconds,
            sent.chat.id,
            sent.message_id,
            context,
        )
        return False

    async def _send_image_challenge(
        self,
        *,
        bot_id: str,
        update: Any,
        context: Any,
        current_ts: float,
    ) -> bool:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from telegram.error import BadRequest
        from telegram.helpers import mention_html

        user = update.effective_user
        user_data = context.user_data

        img_files = [
            f for f in os.listdir(self.cfg.imgs_dir) if f.endswith(".png")
        ]
        if not img_files:
            log.warning(
                "No captcha images found in %s; allowing message through", self.cfg.imgs_dir
            )
            return True

        file_name = random.choice(img_files)
        code = file_name.replace("image_", "").replace(".png", "")
        file_path = self.cfg.imgs_dir / file_name

        codes = ["".join(random.sample(letters, 5)) for _ in range(7)]
        codes.append(code)
        random.shuffle(codes)

        buttons = [
            InlineKeyboardButton(x, callback_data=f"vcode_{x}_{user.id}")
            for x in codes
        ]
        button_matrix = [buttons[i : i + 4] for i in range(0, len(buttons), 4)]
        caption = (
            f"{mention_html(user.id, user.first_name)}"
            "请选择图片中的文字。回答错误将无法联系客服。"
        )

        photo_cached = context.bot_data.get(f"image|{code}")
        try:
            if not photo_cached:
                raise BadRequest("No cached photo")
            sent = await update.message.reply_photo(
                photo=photo_cached,
                caption=caption,
                reply_markup=InlineKeyboardMarkup(button_matrix),
                parse_mode="HTML",
            )
        except BadRequest:
            with open(file_path, "rb") as local_photo:
                sent = await update.message.reply_photo(
                    photo=local_photo,
                    caption=caption,
                    reply_markup=InlineKeyboardMarkup(button_matrix),
                    parse_mode="HTML",
                )
            biggest_photo = sorted(sent.photo, key=lambda x: x.file_size, reverse=True)[0]
            context.bot_data[f"image|{code}"] = biggest_photo.file_id

        user_data["vcode"] = code
        user_data["vcode_prompt_ts"] = current_ts
        user_data["vcode_fail_count"] = 0
        await delete_message_later(
            bot_id,
            self.cfg.auto_delete_seconds,
            sent.chat.id,
            sent.message_id,
            context,
        )
        return False

    async def handle_vcode_callback(
        self,
        *,
        update: Any,
        context: Any,
        success_message: str,
        on_verified_replay: ReplayCallback | None = None,
        now: float | None = None,
    ) -> bool:
        """Handle ^vcode_ callbacks with exactly ONE query.answer() call."""
        from telegram.helpers import mention_html

        query = update.callback_query
        user = query.from_user
        user_data = context.user_data
        current_ts = now if now is not None else time.time()

        parts = (query.data or "").split("_")
        if len(parts) < 3:
            await query.answer("验证码格式无效")
            return False

        code, target_user_id = parts[1], parts[2]
        if target_user_id != str(user.id):
            await query.answer("这不是你的验证题")
            return False

        expected = user_data.get("vcode")
        prompt_ts = float(user_data.get("vcode_prompt_ts", 0) or 0)
        if (
            self.cfg.mode == "math"
            and prompt_ts > 0
            and (current_ts - prompt_ts) > self.cfg.prompt_ttl_seconds
        ):
            expr, answer, options = generate_math_challenge()
            text, reply_markup = self._build_math_prompt(
                user_id=user.id,
                first_name=user.first_name or "用户",
                expr=expr,
                options=options,
            )
            user_data["vcode"] = answer
            user_data["vcode_prompt_ts"] = current_ts
            await query.answer("题目已过期，已为您刷新新题")
            try:
                await query.message.edit_text(
                    text, reply_markup=reply_markup, parse_mode="HTML"
                )
            except Exception:
                pass
            return False

        if expected is not None and code == str(expected):
            await query.answer("正确，欢迎。")
            user_data["is_human"] = True
            user_data.pop("vcode", None)
            user_data.pop("vcode_prompt_ts", None)
            user_data.pop("vcode_fail_count", None)
            user_data.pop("is_human_error_time", None)

            try:
                await query.message.delete()
            except Exception as exc:
                log.debug("Unable to delete captcha message: %s", exc)

            replayed_count = 0
            if on_verified_replay is not None:
                try:
                    replayed_count = await on_verified_replay(update, context)
                except Exception as exc:
                    log.error(
                        "Failed replaying held messages for user_id=%s: %s",
                        user.id,
                        exc,
                    )

            notice = f"{mention_html(user.id, user.first_name)} , {success_message}"
            if replayed_count > 0:
                notice = (
                    f"✅ 验证通过！已自动将您刚才发送的 {replayed_count} 条消息转发给客服，请稍候回复。"
                )
            await context.bot.send_message(
                update.effective_chat.id,
                notice,
                parse_mode="HTML",
            )
            return True

        # Wrong answer handling
        if self.cfg.mode == "math":
            fails = int(user_data.get("vcode_fail_count", 0) or 0) + 1
            if fails >= self.cfg.max_attempts:
                user_data["is_human_error_time"] = current_ts
                user_data["vcode_fail_count"] = 0
                user_data.pop("vcode", None)
                user_data.pop("vcode_prompt_ts", None)
                await query.answer(
                    f"连续答错 {self.cfg.max_attempts} 次，请 {self.cfg.mute_seconds} 秒后再试"
                )
                try:
                    await query.message.delete()
                except Exception as exc:
                    log.debug("Unable to delete captcha message: %s", exc)
                return False

            user_data["vcode_fail_count"] = fails
            expr, answer, options = generate_math_challenge()
            text, reply_markup = self._build_math_prompt(
                user_id=user.id,
                first_name=user.first_name or "用户",
                expr=expr,
                options=options,
            )
            user_data["vcode"] = answer
            user_data["vcode_prompt_ts"] = current_ts
            remaining_tries = self.cfg.max_attempts - fails
            await query.answer(f"回答错误，已换新题（剩余 {remaining_tries} 次机会）")
            try:
                await query.message.edit_text(
                    text, reply_markup=reply_markup, parse_mode="HTML"
                )
            except Exception:
                pass
            return False

        # Legacy image mode wrong answer
        await query.answer("~错误~，禁言2分钟")
        user_data["is_human_error_time"] = current_ts
        user_data.pop("vcode", None)
        user_data.pop("vcode_prompt_ts", None)
        try:
            await query.message.delete()
        except Exception as exc:
            log.debug("Unable to delete captcha message: %s", exc)
        return False
