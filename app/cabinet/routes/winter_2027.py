"""Cabinet API for the winter season."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user, require_permission
from app.database.models import RecapPlay, Transaction, TransactionType, User
from app.services.winter_2027 import (
    CLAIM,
    MSK,
    Game,
    active,
    budget,
    check,
    config,
    ensure,
    interactions,
    ledger,
    members,
    ops,
    orders,
    outbox,
    rewards,
)
from app.services.winter_checkout import Confirmation, Selection, checkout


router = APIRouter(tags=['Winter 2027'])
ROOT = '/events/ny-2027'
ADMIN = '/admin' + ROOT
DB = Annotated[AsyncSession, Depends(get_cabinet_db)]
Viewer = Annotated[User, Depends(get_current_cabinet_user)]
Key = Annotated[UUID, Header(alias='Idempotency-Key')]
access = [Depends(require_permission('stats:read', 'users:read'))]


def clock():
    return datetime.now(UTC)


@router.get(ROOT + '/state')
async def state(db: DB, user: Viewer, response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    return await Game(db, user, clock()).state()


@router.get(ROOT + '/operations/{key}')
async def operation(db: DB, user: Viewer, key: UUID, response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    row = (await db.execute(sa.select(ops).where(ops.c.user_id == user.id, ops.c.key == str(key)))).first()
    if row:
        return dict(state='done', result=row.result, createdAt=row.created_at)
    order = await db.scalar(sa.select(orders.c.state).where(orders.c.user_id == user.id, orders.c.id == str(key)))
    check(order, 'Операция не найдена', 404)
    return dict(state=order)


@router.get(ROOT + '/rewards')
@router.get(ROOT + '/prizes')
@router.get(ROOT + '/tasks')
@router.get(ROOT + '/shop')
async def resources(
    request: Request,
    db: DB,
    user: Viewer,
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
):
    game = Game(db, user, clock())
    response.headers['Cache-Control'] = 'private, no-store'
    s = await game.state()
    name = request.url.path.rstrip('/').split('/')[-1]
    if name == 'prizes':
        return dict(version=game.cfg['version'], odds=s.get('oddsBySource', {}), tokens=s.get('tokens', {}))
    entries = s['history' if name == 'rewards' else name]
    return dict(version=game.cfg['version'], total=len(entries), items=entries[offset : offset + limit])


async def execute(db, user, path, data, key):
    game = Game(db, user, clock())
    try:
        result = await game.execute(path, data, str(key))
        await db.commit()
        state = await game.state()
        return state | result
    except Exception:
        await db.rollback()
        raise


def register(path):
    async def action(db: DB, user: Viewer, idempotency_key: Key, body: dict):
        return await execute(db, user, path, body, idempotency_key)

    router.add_api_route(ROOT + '/' + path, action, methods=['POST'], name='winter_' + path.replace('/', '_'))


for path in (
    'start',
    'visit',
    'story-view',
    'admin/config',
    'admin/draft',
    'admin/validate',
    'admin/stop',
    'admin/retry',
):
    register(path)


@router.post(ROOT + '/calendar/{day}/{verb}')
async def calendar(day: date, verb: Literal['open', 'restore'], body: dict, db: DB, user: Viewer, key: Key):
    return await execute(db, user, f'calendar/{day}/{verb}', body, key)


@router.post(ROOT + '/shop/{sku}/buy')
async def buy(sku: str, body: dict, db: DB, user: Viewer, key: Key):
    return await execute(db, user, f'shop/{sku}/buy', body, key)


@router.post(ROOT + '/tasks/{task}/verify')
async def verify(task: str, body: dict, db: DB, user: Viewer, key: Key):
    return await execute(db, user, f'tasks/{task}/verify', body, key)


@router.post(ROOT + '/rewards/{rid}/apply')
async def apply(rid: UUID, body: dict, db: DB, user: Viewer, key: Key):
    return await execute(db, user, f'rewards/{rid}/apply', body, key)


@router.post(ROOT + '/renew/quote')
async def quote(body: Selection, db: DB, user: Viewer):
    return await checkout(db, user, body, clock())


@router.post(ROOT + '/renew/confirm')
async def confirm(body: Confirmation, db: DB, user: Viewer, key: Key):
    return await checkout(db, user, body, clock(), str(key))


@router.get(ADMIN + '/economy', dependencies=[*access, Depends(require_permission('payments:read'))])
async def economy(db: DB, f: Filters):
    bank = (await db.execute(sa.select(budget))).mappings().first()
    result = await f.page(db, sa.select(orders).where(*f.filters(orders)).order_by(orders.c.created_at.desc()))
    result['season'] = dict(bank or {}) | dict(limit=(await config(db))['budget'])
    return result


class Resolution(BaseModel):
    decision: Literal['paid', 'cancelled']
    reference: str = Field(min_length=3, max_length=100)


@router.post(
    ADMIN + '/orders/{order_id}/resolve',
    dependencies=[*access, Depends(require_permission('payments:read', 'payments:edit'))],
)
async def resolve(order_id: UUID, body: Resolution, db: DB, user: Viewer):
    # No money movement here. Confirm a matching payment or release a reviewed hold.
    now = clock()
    oid = str(order_id)
    uid = await db.scalar(sa.select(orders.c.user_id).where(orders.c.id == oid))
    check(uid, 'Заказ не найден', 404)
    await db.execute(sa.select(members.c.user_id).where(members.c.user_id == uid).with_for_update())
    order = (await db.execute(sa.select(orders).where(orders.c.id == oid).with_for_update())).one()
    if order.state == body.decision:
        return {'state': order.state}
    created = order.created_at if order.created_at.tzinfo else order.created_at.replace(tzinfo=UTC)
    check(
        order.state == 'review' or (order.state == 'reserved' and now - created > timedelta(minutes=30)),
        'Операция недоступна для сверки',
    )
    t = Transaction
    payment = (
        await db.execute(
            sa.select(t.id, t.amount_kopeks).where(
                t.user_id == uid,
                t.type == TransactionType.SUBSCRIPTION_PAYMENT.value,
                t.description.contains('[NY27 ' + oid + ']'),
                t.is_completed.is_(True),
            )
        )
    ).one_or_none()
    detail = order.detail.copy()
    released = 0
    if body.decision == 'paid':
        check(payment and payment.amount_kopeks == -detail['amount'], 'Нет соответствующей оплаты')
        detail['transaction'] = payment.id
    else:
        check(not payment, 'Оплата найдена, отмена невозможна')
        released = detail['bonus']
        await db.execute(members.update().where(members.c.user_id == uid).values(bonus=members.c.bonus + released))
    if detail.get('reward'):
        status = 'Использован' if payment else 'Доступен' if now < CLAIM else 'Срок истёк'
        await db.execute(
            rewards.update().where(rewards.c.id == detail['reward'], rewards.c.user_id == uid).values(status=status)
        )
    await db.execute(orders.update().where(orders.c.id == oid).values(state=body.decision, detail=detail))
    await db.execute(
        ledger.insert().values(
            user_id=uid,
            source='resolve:' + oid,
            kind='audit',
            points=0,
            flakes=0,
            bonus=released,
            version=(await config(db))['version'],
            created_at=now,
            detail=dict(author=user.id, reference=body.reference, decision=body.decision),
        )
    )
    await db.commit()
    return {'state': body.decision}


class Interaction(BaseModel):
    event: UUID
    session: UUID
    kind: Literal['show', 'dismiss', 'enter', 'skip', 'tutorial', 'complete', 'view']
    source: Literal[
        'story',
        'banner',
        'menu',
        'bot',
        'profile',
        'tree',
        'guide',
        'faq',
        'rules',
        'calendar',
        'shop',
        'tasks',
        'history',
    ]


@router.post(ROOT + '/interactions')
async def track(body: Interaction, db: DB, user: Viewer):
    now = clock()
    cfg = await config(db)
    check(active(cfg, now))
    count = await db.scalar(
        sa.select(sa.func.count())
        .select_from(interactions)
        .where(interactions.c.user_id == user.id, interactions.c.created_at > now - timedelta(minutes=1))
    )
    check(count < 60, 'Слишком много событий', 429)
    await ensure(
        db,
        interactions,
        user_id=user.id,
        event_id=str(body.event),
        kind=body.kind,
        version=cfg['version'],
        source=body.source,
        session_id=str(body.session),
        created_at=now,
    )
    await db.commit()
    return {'ok': True}


class Report:
    def __init__(
        self,
        response: Response,
        after: date | None = None,
        before: date | None = None,
        source: str | None = None,
        version: int | None = None,
        q: str = Query('', max_length=64),
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=100),
    ):
        response.headers['Cache-Control'] = 'private, no-store'
        self.offset = offset
        self.limit = limit
        self.after = datetime.combine(after, datetime.min.time(), MSK).astimezone(UTC) if after else None
        self.before = (
            datetime.combine(before + timedelta(days=1), datetime.min.time(), MSK).astimezone(UTC) if before else None
        )
        self.version = version
        self.source = source
        self.q = q

    def filters(self, t):
        where = []
        if self.after:
            where.append(t.c.created_at >= self.after)
        if self.before:
            where.append(t.c.created_at < self.before)
        if self.source:
            where.append(
                t.c.user_id.in_(
                    sa.select(interactions.c.user_id).where(interactions.c.source == self.source).correlate(None)
                )
            )
        if self.version is not None:
            if 'version' in t.c:
                where.append(t.c.version == self.version)
            elif t is rewards:
                where.append(t.c.detail['version'].as_integer() == self.version)
            else:
                where.append(t.c.user_id.in_(sa.select(ledger.c.user_id).where(ledger.c.version == self.version)))
        if self.q:
            where.append(
                t.c.user_id.in_(
                    sa.select(User.id)
                    .where(
                        sa.or_(
                            sa.cast(User.id, sa.String) == self.q,
                            sa.cast(User.telegram_id, sa.String) == self.q,
                            User.username.icontains(self.q.lstrip('@'), autoescape=True),
                        )
                    )
                    .correlate(None)
                )
            )
        return where

    async def page(self, db, stmt):
        total = await db.scalar(sa.select(sa.func.count()).select_from(stmt.order_by(None).subquery()))
        return dict(
            now=clock(),
            total=total,
            items=[dict(r) for r in (await db.execute(stmt.offset(self.offset).limit(self.limit))).mappings()],
        )


Filters = Annotated[Report, Depends()]


@router.get(ADMIN + '/summary', dependencies=access)
async def summary(db: DB, f: Filters):
    result = {'now': clock()}
    for key, t, cols in [
        ('entries', interactions, [interactions.c.source, interactions.c.kind]),
        ('progress', members, [members.c.started, members.c.points]),
        ('actions', ledger, [ledger.c.kind]),
        ('dates', ledger, [ledger.c.source, ledger.c.kind]),
        ('prizes', rewards, [rewards.c.kind, rewards.c.tier, rewards.c.status]),
        ('queue', outbox, [outbox.c.state]),
    ]:
        stmt = (
            sa.select(
                *cols,
                sa.func.count().label('actions'),
                sa.func.count(sa.distinct(t.c.user_id)).label('people'),
                sa.func.min(t.c.created_at).label('first'),
            )
            .where(*f.filters(t))
            .group_by(*cols)
        )
        if key == 'dates':
            stmt = stmt.where(
                ledger.c.source.like('day:%') | ledger.c.source.like('stage:%') | ledger.c.source.like('visit:%')
            )
        result[key] = [dict(r) for r in (await db.execute(stmt)).mappings()]
    return result


def people():
    views = (
        sa.select(sa.func.count())
        .select_from(RecapPlay)
        .where(RecapPlay.user_id == members.c.user_id, RecapPlay.year == 2026)
        .scalar_subquery()
    )
    return sa.select(
        members.c.user_id,
        User.username,
        members.c.started,
        members.c.views,
        members.c.created_at,
        members.c.last_seen,
        members.c.points,
        members.c.flakes,
        members.c.friends,
        views.label('recapViews'),
    ).join(User, User.id == members.c.user_id)


@router.get(ADMIN + '/participants', dependencies=access)
async def participants(db: DB, f: Filters):
    return await f.page(db, people().where(*f.filters(members)).order_by(members.c.user_id))


def prizes():
    return sa.select(
        *[c for c in rewards.c if c.name != 'detail'], rewards.c.detail['probability'].as_float().label('probability')
    )


@router.get(ADMIN + '/participants/{uid}', dependencies=access)
async def person(uid: int, db: DB, f: Filters):
    row = (await db.execute(people().where(members.c.user_id == uid))).mappings().first()
    check(row, 'Нет данных', 404)
    result = {'now': clock(), 'member': dict(row)}
    for key, t, stmt in [
        (
            'ledger',
            ledger,
            sa.select(ledger.c.source, ledger.c.kind, ledger.c.points, ledger.c.flakes, ledger.c.created_at),
        ),
        ('rewards', rewards, prizes()),
        ('events', interactions, sa.select(interactions.c.source, interactions.c.kind, interactions.c.created_at)),
    ]:
        result[key] = await f.page(db, stmt.where(t.c.user_id == uid, *f.filters(t)).order_by(t.c.created_at.desc()))
    return result


@router.get(ADMIN + '/rewards', dependencies=access)
async def reward_report(db: DB, f: Filters, status: str | None = None):
    stmt = prizes().where(*f.filters(rewards))
    if status:
        stmt = stmt.where(rewards.c.status == status)
    return await f.page(db, stmt.order_by(rewards.c.created_at.desc(), rewards.c.id))


@router.get(ADMIN + '/sync', dependencies=access)
async def sync(db: DB, f: Filters):
    return await f.page(db, sa.select(outbox).where(*f.filters(outbox)).order_by(outbox.c.retry_at, outbox.c.id))
