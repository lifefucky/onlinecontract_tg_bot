"""Track every message sent in a match batch.

Revision ID: 005_match_messages
Revises: 004_match_labels
"""

import sqlalchemy as sa
from alembic import op

revision = "005_match_messages"
down_revision = "004_match_labels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "match_messages",
        sa.Column("telegram_chat_id", sa.BigInteger(), nullable=False),
        sa.Column("telegram_message_id", sa.BigInteger(), nullable=False),
        sa.Column("batch_id", sa.String(32), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("procedure_id", sa.BigInteger()),
        sa.Column("part_index", sa.Integer(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("telegram_chat_id", "telegram_message_id"),
    )
    op.create_index("ix_match_messages_source_sent_at", "match_messages", ["source", "sent_at"])
    op.create_index("ix_match_messages_batch", "match_messages",
                    ["batch_id", "telegram_chat_id", "procedure_id", "part_index"])


def downgrade() -> None:
    op.drop_table("match_messages")
