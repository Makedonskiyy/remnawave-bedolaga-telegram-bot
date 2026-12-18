"""Only balance-funded renewals. Reservations survive uncertain payment outcomes."""

from dataclasses import replace
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, Field

from app.database.crud.user import lock_user_for_pricing
from app.database.models import PaymentMethod, Subscription
from app.services.pricing_engine import pricing_engine
from app.services.subscription_renewal_service import SubscriptionRenewalChargeError, SubscriptionRenewalService
from app.services.winter_2027 import CLAIM, START, Game, check, digest, eligible, members, orders, rewards, settings


class Selection(BaseModel):
    subscriptionId: int = Field(gt=0)
    days: int = Field(gt=0, le=730)
    reward: UUID | None = None


class Confirmation(Selection):
    token: str = Field(min_length=64, max_length=64)


async def price(db, uid, request, now):
    user = await lock_user_for_pricing(db, uid)
    check(not user.restriction_subscription and user.status == 'active', 'Продление недоступно', 403)
    sub = next((s for s in user.subscriptions if s.id == request.subscriptionId), None)
    check(
        sub and await db.scalar(sa.select(Subscription.id).where(Subscription.id == sub.id, *eligible(uid, now))),
        'Подписка недоступна',
    )
    if sub.tariff_id:
        check(sub.tariff and sub.tariff.is_active and not sub.tariff.is_daily, 'Тариф недоступен')
        periods = [int(n) for n in (sub.tariff.period_prices or {})]
    else:
        check(not settings.is_tariffs_mode(), 'Тариф недоступен')
        periods = settings.get_available_renewal_periods()
    check(request.days in periods, 'Этот срок недоступен для подписки')
    pricing = await pricing_engine.calculate_renewal_price(db, sub, request.days, user=user)
    return user, sub, pricing


def amounts(pricing, bonus, pct):
    base = pricing.final_total
    saving = pricing.original_total * pct // 100 if pct else min(bonus, base * 30 // 100)
    total = (pricing.original_total if pct else base) - saving
    check(0 < total < base, 'Действующая скидка выгоднее или бонусов недостаточно')
    return dict(regular=base, saving=saving, amount=total, original=pricing.original_total)


async def checkout(db, user, request, now, key=None):
    uid = user.id
    g = Game(db, user, now)
    await g.load(bool(key))
    signature = digest(request.model_dump(mode='json'))
    if key:
        prior = (await db.execute(sa.select(orders).where(orders.c.id == key))).first()
        if prior:
            check(prior.user_id == uid and prior.detail['signature'] == signature)
            return {'state': prior.state}
    check(g.m['started'] and START <= now < CLAIM and not settings.WINTER_2027_DISABLED, 'Срок действия наград истёк')
    check(
        not await db.scalar(
            sa.select(orders.c.id).where(orders.c.user_id == uid, orders.c.state.in_(['reserved', 'review'])).limit(1)
        ),
        'Предыдущий платёж на проверке',
    )
    pct = 0
    rid = str(request.reward) if request.reward else None
    if rid:
        pct = await db.scalar(
            sa.select(rewards.c.amount).where(
                rewards.c.id == rid, rewards.c.kind == 'code', rewards.c.user_id == uid, rewards.c.status == 'Доступен'
            )
        )
        check(pct, 'Скидка недоступна')
    user, sub, pricing = await price(db, uid, request, now)
    quote = amounts(pricing, g.m['bonus'], pct)
    token = digest([uid, request.subscriptionId, request.days, rid, quote, sub.end_date.isoformat()])
    if not key:
        return quote | dict(token=token)
    check(token == request.token, 'Цена изменилась, пересчитайте сумму')
    check(user.balance_kopeks >= quote['amount'], 'Недостаточно средств на балансе')
    bonus = 0 if rid else quote['saving']
    detail = dict(signature=signature, reward=rid, subscription=sub.id, days=request.days, bonus=bonus, **quote)
    if rid:
        await db.execute(rewards.update().where(rewards.c.id == rid).values(status='В резерве'))
    await g.add('reserve:' + key, kind='reserve', bonus=-bonus)
    await db.execute(members.update().where(members.c.user_id == uid).values(bonus=g.m['bonus']))
    await db.execute(orders.insert().values(id=key, user_id=uid, state='reserved', detail=detail, created_at=now))
    await db.commit()
    # The existing renewal service commits internally. Never replay a reserved charge.
    state = 'cancelled'
    try:
        user, sub, pricing = await price(db, uid, request, now)
        current = amounts(pricing, bonus, pct)
        if (
            token == digest([uid, request.subscriptionId, request.days, rid, current, sub.end_date.isoformat()])
            and user.balance_kopeks >= quote['amount']
        ):
            adjusted = replace(
                pricing,
                final_total=current['amount'],
                promo_group_discount=current['saving'] if pct else pricing.promo_group_discount + bonus,
                promo_offer_discount=0 if pct else pricing.promo_offer_discount,
            )
            state = 'review'
            result = await SubscriptionRenewalService().finalize(
                db,
                user,
                sub,
                adjusted,
                description=f'Продление подписки на {request.days} дней [NY27 {key}]',
                payment_method=PaymentMethod.BALANCE,
            )
            if result.transaction:
                detail['transaction'] = result.transaction.id
                state = 'paid'
    except SubscriptionRenewalChargeError:
        state = 'cancelled'
        await db.rollback()
    except Exception:
        await db.rollback()
    await db.execute(sa.select(members.c.user_id).where(members.c.user_id == uid).with_for_update())
    existing = await db.scalar(sa.select(orders.c.state).where(orders.c.id == key).with_for_update())
    if existing != 'reserved':
        return {'state': existing}
    if state == 'cancelled':
        await db.execute(members.update().where(members.c.user_id == uid).values(bonus=members.c.bonus + bonus))
        await g.add('release:' + key, kind='release', bonus=bonus)
    if rid and state != 'review':
        await db.execute(
            rewards.update().where(rewards.c.id == rid).values(status='Использован' if state == 'paid' else 'Доступен')
        )
    await db.execute(orders.update().where(orders.c.id == key).values(state=state, detail=detail))
    await db.commit()
    return {'state': state}
