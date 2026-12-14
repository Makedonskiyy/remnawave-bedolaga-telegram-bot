"""Triton Routers orders and unique story views."""

import sqlalchemy as sa
from alembic import op

revision = '0137'
down_revision = '0136'
branch_labels = None
depends_on = None


def upgrade():
    # Initial schema uses live Base.metadata on clean installations.
    if not sa.inspect(op.get_bind()).has_table('router_orders'):
        op.create_table(
            'router_orders',
            sa.Column('id', sa.String(36), primary_key=True),
            sa.Column(
                'user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='RESTRICT'), nullable=False, index=True
            ),
            sa.Column('method', sa.Integer, nullable=False),
            sa.Column('sku', sa.String(16), nullable=False),
            sa.Column('rub', sa.Integer, nullable=False),
            sa.Column('recipient', sa.String(150), nullable=False),
            sa.Column('phone', sa.String(16), nullable=False),
            sa.Column('country', sa.String(2), nullable=False),
            sa.Column('city', sa.Integer, nullable=False),
            sa.Column('pickup', sa.String(64), nullable=False),
            sa.Column('address', sa.Text, nullable=False),
            sa.Column('status', sa.String(24), nullable=False, index=True),
            sa.Column('payment_id', sa.String(128), unique=True),
            sa.Column('pay_url', sa.Text),
            sa.Column('tracking', sa.String(32)),
            sa.Column('notified', sa.Boolean, nullable=False),
            sa.Column('created', sa.DateTime(timezone=True), nullable=False),
            sa.Column('paid_at', sa.DateTime(timezone=True)),
        )
    if not sa.inspect(op.get_bind()).has_table('router_story_views'):
        op.create_table(
            'router_story_views',
            sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
            sa.Column('visit', sa.String(36), primary_key=True),
        )


def downgrade():
    op.drop_table('router_story_views')
    op.drop_table('router_orders')
