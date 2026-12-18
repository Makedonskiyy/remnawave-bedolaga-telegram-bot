"""One invitation and completion per account and recap year."""

import sqlalchemy as sa
from alembic import op

revision = '0139'
down_revision = '0138'
branch_labels = None
depends_on = None


def upgrade():
    if 'original_price_kopeks' not in {c['name'] for c in sa.inspect(op.get_bind()).get_columns('transactions')}:
        op.add_column('transactions', sa.Column('original_price_kopeks', sa.Integer, nullable=True))
    if not sa.inspect(op.get_bind()).has_table('recap_views'):
        op.create_table(
            'recap_views',
            sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
            sa.Column('year', sa.Integer, primary_key=True),
            sa.Column('invited_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('finished_at', sa.DateTime(timezone=True)),
        )


def downgrade():
    op.drop_column('transactions', 'original_price_kopeks')
    op.drop_table('recap_views')
