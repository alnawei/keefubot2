"""Repository encapsulating safe, per-bot scoped ticket and message queries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import or_

from .manager import DatabaseManager
from .models import FormnStatus, MediaGroupMesssage, MessageMap, User


@dataclass(frozen=True)
class UserRecord:
    user_id: int
    first_name: Optional[str]
    last_name: Optional[str]
    username: Optional[str]
    is_premium: Optional[bool]
    message_thread_id: int


class TicketRepository:
    """Data access layer bound to one bot's DatabaseManager and admin_group_id."""

    def __init__(self, db_manager: DatabaseManager, admin_group_id: int):
        self.db = db_manager
        self.admin_group_id = int(admin_group_id)

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------

    def upsert_user(
        self,
        *,
        user_id: int,
        first_name: Optional[str],
        last_name: Optional[str],
        username: Optional[str],
        is_premium: Optional[bool] = None,
    ) -> UserRecord:
        with self.db.session_scope() as session:
            user = session.query(User).filter(User.user_id == user_id).first()
            if user is None:
                user = User(
                    user_id=user_id,
                    first_name=first_name,
                    last_name=last_name,
                    username=username,
                    is_premium=is_premium,
                    message_thread_id=0,
                )
                session.add(user)
                session.flush()
            else:
                user.first_name = first_name
                user.last_name = last_name
                user.username = username
                if is_premium is not None:
                    user.is_premium = is_premium
            return UserRecord(
                user_id=user.user_id,
                first_name=user.first_name,
                last_name=user.last_name,
                username=user.username,
                is_premium=user.is_premium,
                message_thread_id=user.message_thread_id or 0,
            )

    def get_user_by_id(self, user_id: int) -> Optional[UserRecord]:
        with self.db.session_scope() as session:
            user = session.query(User).filter(User.user_id == user_id).first()
            if user is None:
                return None
            return UserRecord(
                user_id=user.user_id,
                first_name=user.first_name,
                last_name=user.last_name,
                username=user.username,
                is_premium=user.is_premium,
                message_thread_id=user.message_thread_id or 0,
            )

    def get_user_by_thread_id(self, message_thread_id: int) -> Optional[UserRecord]:
        if not message_thread_id:
            return None
        with self.db.session_scope() as session:
            user = (
                session.query(User)
                .filter(User.message_thread_id == message_thread_id)
                .first()
            )
            if user is None:
                return None
            return UserRecord(
                user_id=user.user_id,
                first_name=user.first_name,
                last_name=user.last_name,
                username=user.username,
                is_premium=user.is_premium,
                message_thread_id=user.message_thread_id or 0,
            )

    def set_user_thread_id(self, user_id: int, message_thread_id: int) -> None:
        with self.db.session_scope() as session:
            user = session.query(User).filter(User.user_id == user_id).first()
            if user is not None:
                user.message_thread_id = message_thread_id

    def assign_user_thread_if_unset(self, user_id: int, message_thread_id: int) -> int:
        """Atomically bind a topic only if none is bound; returns the effective thread_id."""
        with self.db.session_scope() as session:
            user = session.query(User).filter(User.user_id == user_id).first()
            if user is None:
                raise ValueError(f"User {user_id} does not exist")
            if not user.message_thread_id:
                user.message_thread_id = int(message_thread_id)
            return int(user.message_thread_id)

    def list_all_user_ids(self) -> list[int]:
        with self.db.session_scope() as session:
            rows = session.query(User.user_id).all()
            return [int(row[0]) for row in rows]

    # ------------------------------------------------------------------
    # Forum Topic Status (scoped by admin_group_id, compatible with legacy NULL)
    # ------------------------------------------------------------------

    def get_topic_status(self, message_thread_id: int) -> Optional[str]:
        if not message_thread_id:
            return None
        with self.db.session_scope() as session:
            row = (
                session.query(FormnStatus)
                .filter(
                    FormnStatus.message_thread_id == message_thread_id,
                    or_(
                        FormnStatus.chat_id == self.admin_group_id,
                        FormnStatus.chat_id.is_(None),
                    ),
                )
                .order_by(FormnStatus.id.desc())
                .first()
            )
            return row.status if row is not None else None

    def set_topic_status(self, message_thread_id: int, status: str) -> None:
        with self.db.session_scope() as session:
            row = (
                session.query(FormnStatus)
                .filter(
                    FormnStatus.message_thread_id == message_thread_id,
                    or_(
                        FormnStatus.chat_id == self.admin_group_id,
                        FormnStatus.chat_id.is_(None),
                    ),
                )
                .first()
            )
            if row is None:
                session.add(
                    FormnStatus(
                        chat_id=self.admin_group_id,
                        message_thread_id=message_thread_id,
                        status=status,
                    )
                )
            else:
                row.chat_id = self.admin_group_id
                row.status = status

    # ------------------------------------------------------------------
    # Message Mapping (scoped by user_id to prevent cross-user quote collision)
    # ------------------------------------------------------------------

    def save_message_map(
        self,
        *,
        user_id: int,
        user_chat_message_id: int,
        group_chat_message_id: int,
    ) -> bool:
        """Idempotently save a bidirectional message mapping; returns False if already mapped."""
        uid = int(user_id)
        umsg = int(user_chat_message_id)
        gmsg = int(group_chat_message_id)
        with self.db.session_scope() as session:
            existing = (
                session.query(MessageMap)
                .filter(
                    MessageMap.user_id == uid,
                    MessageMap.user_chat_message_id == umsg,
                    MessageMap.group_chat_message_id == gmsg,
                )
                .first()
            )
            if existing is not None:
                return False
            session.add(
                MessageMap(
                    user_id=uid,
                    user_chat_message_id=umsg,
                    group_chat_message_id=gmsg,
                )
            )
            return True

    def find_group_message_id(
        self, *, user_id: int, user_chat_message_id: int
    ) -> Optional[int]:
        with self.db.session_scope() as session:
            row = (
                session.query(MessageMap)
                .filter(
                    MessageMap.user_id == int(user_id),
                    MessageMap.user_chat_message_id == int(user_chat_message_id),
                )
                .order_by(MessageMap.id.desc())
                .first()
            )
            return int(row.group_chat_message_id) if row is not None else None

    def find_user_message_id(
        self, *, user_id: int, group_chat_message_id: int
    ) -> Optional[int]:
        with self.db.session_scope() as session:
            row = (
                session.query(MessageMap)
                .filter(
                    MessageMap.user_id == int(user_id),
                    MessageMap.group_chat_message_id == int(group_chat_message_id),
                )
                .order_by(MessageMap.id.desc())
                .first()
            )
            return int(row.user_chat_message_id) if row is not None else None

    def list_user_message_ids(self, user_id: int) -> list[int]:
        with self.db.session_scope() as session:
            rows = (
                session.query(MessageMap.user_chat_message_id)
                .filter(MessageMap.user_id == int(user_id))
                .all()
            )
            return [int(row[0]) for row in rows if row[0] is not None]

    # ------------------------------------------------------------------
    # Media Group Staging
    # ------------------------------------------------------------------

    def save_media_group_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        media_group_id: str | int,
        is_header: bool = False,
        caption_html: Optional[str] = None,
    ) -> bool:
        """Idempotently stage a media group item; returns False if already staged."""
        cid = int(chat_id)
        mid = int(message_id)
        with self.db.session_scope() as session:
            existing = (
                session.query(MediaGroupMesssage)
                .filter(
                    MediaGroupMesssage.chat_id == cid,
                    MediaGroupMesssage.message_id == mid,
                )
                .first()
            )
            if existing is not None:
                return False
            session.add(
                MediaGroupMesssage(
                    chat_id=cid,
                    message_id=mid,
                    media_group_id=media_group_id,
                    is_header=is_header,
                    caption_html=caption_html,
                )
            )
            return True

    def list_media_group_message_ids(
        self, *, chat_id: int, media_group_id: str | int
    ) -> list[int]:
        with self.db.session_scope() as session:
            rows = (
                session.query(MediaGroupMesssage.message_id)
                .filter(
                    MediaGroupMesssage.chat_id == int(chat_id),
                    MediaGroupMesssage.media_group_id == media_group_id,
                )
                .order_by(MediaGroupMesssage.id.asc())
                .all()
            )
            return [int(row[0]) for row in rows]
