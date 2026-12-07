"""Keep the summary of a match card for in-message navigation."""

import sqlalchemy as sa
from alembic import op

revision = "006_match_card_views"
down_revision = "005_match_messages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("match_offers", sa.Column("card_json", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("match_offers") as table:
        table.drop_column("card_json")
