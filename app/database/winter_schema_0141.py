"""Frozen schema shared by Alembic 0141 and the fresh database bootstrap."""

import sqlalchemy as sa


def declare(metadata):
    def col(name, kind=sa.Integer, **kwargs):
        return sa.Column(name, kind, nullable=False, **kwargs)

    def uid(**kwargs):
        return sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, **kwargs)

    def at():
        return col('created_at', sa.DateTime(timezone=True), index=True)

    return (
        sa.Table(
            'winter_2027_rules', metadata, col('version', primary_key=True), col('config', sa.JSON), col('author'), at()
        ),
        sa.Table('winter_2027_budget', metadata, col('id', primary_key=True), col('spent'), col('reserved')),
        sa.Table(
            'winter_2027_members',
            metadata,
            uid(primary_key=True),
            col('started', sa.Boolean),
            col('points'),
            col('flakes'),
            col('bonus'),
            col('views'),
            col('friends'),
            sa.CheckConstraint('points BETWEEN 0 AND 100 AND flakes >= 0 AND bonus >= 0 AND views BETWEEN 0 AND 3'),
            col('last_seen', sa.DateTime(timezone=True)),
            at(),
        ),
        sa.Table(
            'winter_2027_ledger',
            metadata,
            col('id', primary_key=True),
            uid(index=True),
            col('source', sa.String(130)),
            col('kind', sa.String(32)),
            col('flakes'),
            col('points'),
            col('bonus'),
            col('detail', sa.JSON),
            col('version'),
            at(),
            sa.UniqueConstraint('user_id', 'source'),
        ),
        sa.Table(
            'winter_2027_rewards',
            metadata,
            col('id', sa.String(36), primary_key=True),
            uid(index=True),
            col('source', sa.String(130)),
            col('kind', sa.String(20)),
            col('amount'),
            col('tier'),
            col('status', sa.String(24)),
            col('detail', sa.JSON),
            at(),
            sa.UniqueConstraint('user_id', 'source'),
        ),
        sa.Table(
            'winter_2027_operations',
            metadata,
            uid(primary_key=True),
            col('key', sa.String(64), primary_key=True),
            col('signature', sa.String(64)),
            col('result', sa.JSON),
            at(),
        ),
        sa.Table(
            'winter_2027_outbox',
            metadata,
            col('id', sa.String(36), primary_key=True),
            uid(index=True),
            col('subscription_id'),
            col('attempts'),
            col('state', sa.String(16), index=True),
            col('retry_at', sa.DateTime(timezone=True)),
            at(),
        ),
        sa.Table(
            'winter_2027_orders',
            metadata,
            col('id', sa.String(36), primary_key=True),
            uid(index=True),
            col('state', sa.String(24), index=True),
            col('detail', sa.JSON),
            at(),
        ),
        sa.Table(
            'winter_2027_interactions',
            metadata,
            uid(primary_key=True),
            col('event_id', sa.String(64), primary_key=True),
            col('kind', sa.String(32), index=True),
            col('source', sa.String(24)),
            col('session_id', sa.String(64)),
            col('version'),
            at(),
        ),
    )
