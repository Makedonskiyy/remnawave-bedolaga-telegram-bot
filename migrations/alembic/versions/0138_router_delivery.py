import sqlalchemy as sa
from alembic import op

revision = '0138'
down_revision = '0137'
branch_labels = None
depends_on = None


def upgrade():
    if 'delivery_rub' not in {col['name'] for col in sa.inspect(op.get_bind()).get_columns('router_orders')}:
        op.add_column('router_orders', sa.Column('delivery_rub', sa.Integer, nullable=False, server_default='0'))


def downgrade():
    op.drop_column('router_orders', 'delivery_rub')
