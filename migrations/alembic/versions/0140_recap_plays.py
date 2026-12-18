"""Idempotent report playback records."""

import sqlalchemy as sa
from alembic import op

revision = '0140'
down_revision = '0139'
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table('recap_plays'):
        op.create_table(
            'recap_plays',
            sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
            sa.Column('year', sa.Integer, primary_key=True),
            sa.Column('view_id', sa.String(36), primary_key=True),
            sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('finished_at', sa.DateTime(timezone=True)),
        )


def downgrade():
    op.drop_table('recap_plays')
