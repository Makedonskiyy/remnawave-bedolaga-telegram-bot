"""New Year 2027, independent of recap playback."""

import sqlalchemy as sa
from alembic import op
from app.database.winter_schema_0141 import declare

revision = '0141'
down_revision = '0140'
branch_labels = None
depends_on = None


def tables():
    metadata = sa.MetaData()
    sa.Table('users', metadata, sa.Column('id', sa.Integer, primary_key=True))
    return declare(metadata)


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    expected = tables()
    # Do not silently stamp a manually created or incomplete table as current.
    for table in expected:
        if not inspector.has_table(table.name):
            continue
        columns = {c['name'] for c in inspector.get_columns(table.name)}
        primary = inspector.get_pk_constraint(table.name)['constrained_columns']
        unique = {tuple(c['column_names']) for c in inspector.get_unique_constraints(table.name)}
        if (
            set(table.c.keys()) - columns
            or primary != list(table.primary_key.columns.keys())
            or any(
                tuple(c.columns.keys()) not in unique for c in table.constraints if isinstance(c, sa.UniqueConstraint)
            )
        ):
            raise RuntimeError(f'Incompatible partial winter schema: {table.name}')
    for table in expected:
        table.create(bind, checkfirst=True)
        for index in table.indexes:
            index.create(bind, checkfirst=True)


def downgrade():
    for table in reversed(tables()):
        table.drop(op.get_bind(), checkfirst=True)
