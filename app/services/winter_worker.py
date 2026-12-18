"""Durable delivery. A retry sends the latest absolute expiry, never another extension."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from app.database.models import Subscription, User
from app.services.winter_2027 import CLAIM, END, START, Game, active, config, members, outbox, rewards, settings


logger = logging.getLogger(__name__)


async def deliver(db, now):
    row = (
        await db.execute(
            sa.select(outbox)
            .where(outbox.c.state == 'pending', outbox.c.retry_at <= now)
            .order_by(outbox.c.retry_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).first()
    if not row:
        return False
    sub = await db.scalar(
        sa.select(Subscription)
        .options(sa.orm.lazyload('*'))
        .where(Subscription.id == row.subscription_id, Subscription.user_id == row.user_id)
        .with_for_update()
    )
    panel_id = sub.remnawave_id if sub else None
    if not settings.is_multi_tariff_enabled():
        panel_id = await db.scalar(sa.select(User.remnawave_id).where(User.id == row.user_id)) or panel_id
    attempts = row.attempts + 1
    try:
        if not sub or not panel_id or sub.is_trial or sub.status != 'active' or sub.end_date <= now:
            raise ValueError('Subscription unavailable')
        from app.services.remnawave_service import RemnaWaveService

        async with asyncio.timeout(12), RemnaWaveService().get_api_client() as api:
            updated = await api.update_user(panel_id, expire_at=sub.end_date)
            if not updated:
                raise RuntimeError('Empty response')
        state = 'done'
    except Exception as exc:
        logger.warning('Winter sync %s: %s', row.id, type(exc).__name__)
        state = 'failed' if attempts >= 8 else 'pending'
    await db.execute(
        outbox.update()
        .where(outbox.c.id == row.id)
        .values(attempts=attempts, state=state, retry_at=now + timedelta(seconds=min(3600, 15 * 2**attempts)))
    )
    await db.execute(
        rewards.update()
        .where(rewards.c.id == row.id)
        .values(status={'done': 'Применено', 'failed': 'Требуется проверка', 'pending': 'Синхронизация'}[state])
    )
    if state == 'done':
        from uuid import NAMESPACE_URL, uuid5

        await db.execute(
            outbox.insert().values(
                id=str(uuid5(NAMESPACE_URL, 'triton:notify:' + row.id)),
                user_id=row.user_id,
                subscription_id=row.subscription_id,
                state='notify',
                attempts=0,
                retry_at=now,
                created_at=now,
            )
        )
    return True


async def notify(db, now, bot):
    row = (
        await db.execute(
            sa.select(outbox)
            .where(outbox.c.state == 'notify', outbox.c.retry_at <= now)
            .order_by(outbox.c.retry_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).first()
    if not row:
        return False
    telegram_id = await db.scalar(sa.select(User.telegram_id).where(User.id == row.user_id))
    attempts = row.attempts + 1
    state = 'done'
    if telegram_id:
        try:
            async with asyncio.timeout(10):
                await bot.send_message(telegram_id, '🎄 Награда применена. Новый срок подписки уже в личном кабинете.')
        except Exception as exc:
            logger.warning('Winter notification %s: %s', row.id, type(exc).__name__)
            state = 'notify_failed' if attempts >= 4 else 'notify'
    await db.execute(
        outbox.update()
        .where(outbox.c.id == row.id)
        .values(attempts=attempts, state=state, retry_at=now + timedelta(seconds=30 * 2**attempts))
    )
    return True


async def run(bot):
    from app.database.database import AsyncSessionLocal

    cursor = 0
    scan_at = datetime.now(UTC)
    expired = False
    while True:
        delay = 30
        try:
            now = datetime.now(UTC)
            if now >= START and not settings.WINTER_2027_DISABLED:
                async with AsyncSessionLocal.begin() as db:
                    if await deliver(db, now):
                        delay = 0
                    if now >= CLAIM and not expired:
                        await db.execute(
                            rewards.update()
                            .where(rewards.c.status.in_(['Доступен', 'Выберите подписку']))
                            .values(status='Срок истёк')
                        )
                async with AsyncSessionLocal.begin() as db:
                    if await notify(db, now, bot):
                        delay = 0.1
                if now >= CLAIM:
                    expired = True
                if scan_at <= now < CLAIM:
                    async with AsyncSessionLocal() as db:
                        if now >= END or active(await config(db), now):
                            ids = list(
                                await db.scalars(
                                    sa.select(members.c.user_id)
                                    .where(members.c.started.is_(True), members.c.user_id > cursor)
                                    .order_by(members.c.user_id)
                                    .limit(50)
                                )
                            )
                            cursor = ids[-1] if ids else 0
                            if ids:
                                delay = 1
                            else:
                                scan_at = now + timedelta(minutes=60 if now >= END else 15)
                            for uid in ids:
                                try:
                                    user = await db.get(User, uid)
                                    if user and user.status == 'active':
                                        game = Game(db, user, datetime.now(UTC))
                                        await game.execute(
                                            'reconcile', {}, 'worker-' + str(int(now.timestamp()) // 900)
                                        )
                                        await db.commit()
                                except Exception:
                                    await db.rollback()
                                    logger.exception('Winter task reconciliation failed for %s', uid)
        except Exception:
            logger.exception('Winter worker failed')
            delay = 30
        await asyncio.sleep(delay)
