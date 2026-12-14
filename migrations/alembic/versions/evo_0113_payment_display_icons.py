"""Allow cabinet admins to select payment method and option icons."""

import sqlalchemy as sa
from alembic import op


revision = 'evo_0113'
down_revision = 'evo_0112'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('payment_method_configs', sa.Column('display_icon', sa.String(12), nullable=True))
    op.add_column('payment_method_configs', sa.Column('option_icons', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('payment_method_configs', 'option_icons')
    op.drop_column('payment_method_configs', 'display_icon')
