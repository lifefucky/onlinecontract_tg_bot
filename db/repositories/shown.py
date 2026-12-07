from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import MatchMessage, ShownProcedure


async def known_keys(session: AsyncSession, telegram_chat_id: int) -> set[int]:
    """Procedure ids this chat was already sent. The stored hash does not matter."""
    rows = await session.execute(
        select(ShownProcedure.procedure_id).where(
            ShownProcedure.telegram_chat_id == telegram_chat_id
        )
    )
    return {int(procedure_id) for procedure_id in rows.scalars().all()}


async def mark_shown(
    session: AsyncSession,
    *,
    telegram_chat_id: int,
    procedure_id: int,
    content_hash: str,
    bucket: str,
) -> None:
    session.add(
        ShownProcedure(
            telegram_chat_id=telegram_chat_id,
            procedure_id=procedure_id,
            content_hash=content_hash,
            bucket=bucket,
        )
    )
    await session.flush()


async def record_message(
    session: AsyncSession, *, chat_id: int, message_id: int, sent_at: datetime,
    batch_id: str, source: str, procedure_id: int | None, part_index: int,
) -> None:
    """Record each Telegram acknowledgement independently of full card delivery."""
    await session.execute(insert(MatchMessage).values(
        telegram_chat_id=chat_id, telegram_message_id=message_id,
        sent_at=sent_at.astimezone(timezone.utc), batch_id=batch_id, source=source,
        procedure_id=procedure_id, part_index=part_index,
    ).on_conflict_do_nothing(index_elements=["telegram_chat_id", "telegram_message_id"]))
