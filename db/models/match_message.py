"""One actual Telegram message from a procurement feed or pilot batch."""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base


class MatchMessage(Base):
    __tablename__ = "match_messages"
    __table_args__ = (
        Index("ix_match_messages_source_sent_at", "source", "sent_at"),
        Index("ix_match_messages_batch", "batch_id", "telegram_chat_id", "procedure_id", "part_index"),
    )

    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(16))
    procedure_id: Mapped[int | None] = mapped_column(BigInteger)
    part_index: Mapped[int] = mapped_column(Integer)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
