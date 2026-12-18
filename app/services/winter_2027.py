"""Server-authoritative winter season. All writes in the caller's transaction."""

import hashlib
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as lite_insert

from app.config import settings
from app.database.models import Base, RouterOrder, Subscription, SubscriptionEvent, Transaction, TransactionType, User
from app.services.rbac_bootstrap_service import is_user_admin_by_env
from app.services.recap_2026 import MSK


rules, budget, members, ledger, rewards, ops, outbox, orders, interactions = [
    Base.metadata.tables['winter_2027_' + key]
    for key in ['rules', 'budget', 'members', 'ledger', 'rewards', 'operations', 'outbox', 'orders', 'interactions']
]
START = datetime(2026, 12, 22, tzinfo=MSK)
END = START + timedelta(days=15)
CLAIM = END + timedelta(days=10)
DATES = [str((START + timedelta(days=i)).date()) for i in range(15)]
DEFAULT = dict(
    enabled=True,
    budget=3_000_000,
    weights=[45, 30, 17, 7, 1],
    start=START.strftime('%Y-%m-%dT%H:%M'),
    end=END.strftime('%Y-%m-%dT%H:%M'),
    version=0,
)
SHOP = {
    'restore': ('Восстановить день', 75, 5, 'restore', 0),
    'box': ('Случайный подарок', 150, 3, 'box', 0),
    'one': ('1 день VPN', 100, 5, 'vpn', 1440),
    'three': ('3 дня VPN', 250, 3, 'vpn', 4320),
    'week': ('7 дней VPN', 500, 2, 'vpn', 10080),
    'month': ('30 дней VPN', 1800, 1, 'vpn', 43200),
    'bonus': ('50 ₽ бонусами', 300, 2, 'bonus', 50),
    'discount': ('Скидка 35%', 250, 1, 'code', 35),
    'half': ('Скидка 50%', 500, 1, 'code', 50),
    'badge': ('Значок «Север»', 200, 1, 'badge', 1),
}
STAGES = {
    10: ('flakes', 30),
    25: ('vpn', 1440),
    40: ('flakes', 50),
    50: ('vpn', 4320),
    65: ('bonus', 50),
    75: ('vpn', 7200),
    90: ('flakes', 100),
    100: ('vpn', 10080),
}
POOL = [
    ([180, 360, 720], [10, 15], 15, 30),
    ([1440, 2880], [25, 30], 25, 50),
    ([4320, 7200], [50, 75], 35, 100),
    ([10080, 14400], [100, 150], 50, 200),
    ([43200, 86400], [300, 500], 90, 0),
]


def title(kind, n):
    if kind == 'vpn':
        if n < 1440:
            return str(n // 60) + (' часа VPN' if n == 180 else ' часов VPN')
        d = n // 1440
        return str(d) + (' день VPN' if d == 1 else ' дня VPN' if d in (2, 3) else ' дней VPN')
    return {'badge': 'Значок «Север»', 'flakes': f'{n} снежинок', 'bonus': f'{n} ₽ бонусами', 'code': f'Скидка {n}%'}[
        kind
    ]


def check(condition, msg='Обновите страницу и повторите действие', status=409):
    if not condition:
        raise HTTPException(status, msg)


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def odds(history, weights, free, day):
    draws = [p for p in history if p.get('random')]
    pity = len(draws) >= 3 and not any(p['tier'] for p in draws[:3])
    low = 2 if day in (9, 10) else int(day in (3, 14) or pity)
    minutes = sum(p.get('minutes', 0) for p in draws)
    groups = {}
    for i, (vpn, rub, code, flakes) in enumerate(POOL):
        if i < low or sum(p['tier'] == i for p in draws) >= {3: 2, 4: 1}.get(i, 99):
            continue
        options = [*(('vpn', v) for v in vpn), *(('bonus', v) for v in rub), ('code', code), ('flakes', flakes)]
        valid = []
        for j, (k, v) in enumerate(options):
            if not v or (k == 'vpn' and minutes + v > 86400) or (k == 'bonus' and v > free):
                continue
            if draws and title(k, v) == draws[0]['title']:
                continue
            valid.append((k, v, [50, 15, 15, 5, 15][j] if i == 4 else 1))
        if valid:
            groups[i] = valid
    total = sum(weights[i] for i in groups)
    return [
        dict(
            kind=k, amount=v, title=title(k, v), tier=i, percent=100 * weights[i] / total * w / sum(x[2] for x in group)
        )
        for i, group in groups.items()
        for k, v, w in group
    ]


def draw(options):
    check(len(options) >= 2, 'Розыгрыш приостановлен')
    r = secrets.randbelow(10**12) / 10**10
    for item in options:
        r -= item['percent']
        if r < 0:
            return item
    return options[-1]


async def ensure(db, table, **values):
    insert = pg_insert if db.get_bind().dialect.name == 'postgresql' else lite_insert
    await db.execute(insert(table).values(**values).on_conflict_do_nothing())


async def config(db):
    return await db.scalar(sa.select(rules.c.config).order_by(rules.c.version.desc()).limit(1)) or DEFAULT


def active(cfg, now):
    return (
        not settings.WINTER_2027_DISABLED
        and cfg['enabled']
        and datetime.fromisoformat(cfg['start']).replace(tzinfo=MSK)
        <= now
        < datetime.fromisoformat(cfg['end']).replace(tzinfo=MSK)
    )


def eligible(uid, now):
    return (
        Subscription.user_id == uid,
        Subscription.status == 'active',
        Subscription.is_trial.is_(False),
        ~Subscription.dedicated_server_orders.any(),
        Subscription.end_date > now,
    )


class Game:
    def __init__(self, db, user, now):
        self.db = db
        self.user = user
        self.uid = user.id
        self.now = now.astimezone(UTC)
        self.day = (now.astimezone(MSK).date() - START.date()).days
        self.admin = is_user_admin_by_env(user).is_admin
        self.result = {}
        self.initial = dict(
            user_id=self.uid,
            started=False,
            points=0,
            flakes=0,
            bonus=0,
            views=0,
            friends=0,
            last_seen=self.now,
            created_at=self.now,
        )
        self.bank = dict(id=1, spent=0, reserved=0)

    async def load(self, write=False):
        db = self.db
        if write:
            await ensure(db, members, **self.initial)
            await ensure(db, budget, **self.bank)
        for key, t, where, default in [
            ('m', members, members.c.user_id == self.uid, self.initial),
            ('bank', budget, budget.c.id == 1, self.bank),
        ]:
            q = sa.select(t).where(where)
            row = (await db.execute(q.with_for_update() if write else q)).mappings().first()
            setattr(self, key, dict(row or default))
        self.original_bank = self.bank.copy()
        self.cfg = await config(db)
        self.logs = {}
        self.history = []
        if self.m['started']:
            self.logs = {r.source: r for r in await db.execute(sa.select(ledger).where(ledger.c.user_id == self.uid))}
            self.history = [
                r.detail | dict(id=r.id, tier=r.tier, status=r.status)
                for r in await db.execute(
                    sa.select(rewards)
                    .where(rewards.c.user_id == self.uid)
                    .order_by(rewards.c.created_at.desc(), rewards.c.id.desc())
                )
            ]
            seq = {row.source: row.id for row in self.logs.values()}
            self.history.sort(key=lambda p: seq.get(p.get('origin'), 0), reverse=True)
        self.progress = sum(r.detail.get('raw', r.points) for r in self.logs.values())
        self.opened = [i for i in range(15) if f'day:{i}' in self.logs]
        self.restored = [i for i in self.opened if self.logs[f'day:{i}'].kind == 'restore']

    @property
    def free(self):
        return self.cfg['budget'] - self.bank['spent'] - self.bank['reserved']

    def used(self, sku):
        return len(self.restored) if sku == 'restore' else sum(s.startswith('shop:' + sku + ':') for s in self.logs)

    async def add(self, source, flakes=0, points=0, bonus=0, kind='task', **detail):
        if source in self.logs:
            return False
        m = self.m
        detail['raw'] = points
        self.progress += points
        points = max(0, min(self.progress, 100)) - m['points']
        check(m['flakes'] + flakes >= 0, 'Недостаточно снежинок')
        m['flakes'] += flakes
        m['points'] += points
        m['bonus'] += bonus
        await self.db.execute(
            ledger.insert().values(
                user_id=self.uid,
                source=source,
                flakes=flakes,
                points=points,
                bonus=bonus,
                kind=kind,
                detail=detail,
                version=self.cfg['version'],
                created_at=self.now,
            )
        )
        self.logs[source] = None
        return True

    async def grant(self, source, k, v, tier=0, **detail):
        if k == 'bonus':
            if source == 'stage:65':
                self.bank['reserved'] -= 50
            check(v <= self.free, 'Лимит бонусов исчерпан')
            self.bank['spent'] += v
        await self.add(source, v if k == 'flakes' else 0, bonus=v * 100 if k == 'bonus' else 0, kind='grant')
        status = {'vpn': 'Выберите подписку', 'code': 'Доступен'}.get(k, 'Начислено')
        data = dict(title=title(k, v), date=self.now.isoformat(), version=self.cfg['version'], origin=source, **detail)
        if k == 'vpn':
            data['minutes'] = v
        if k == 'code':
            data['code'] = 'NY-' + secrets.token_hex(6).upper()
        rid = str(uuid4())
        await self.db.execute(
            rewards.insert().values(
                id=rid,
                user_id=self.uid,
                source=source,
                kind=k,
                amount=v,
                tier=tier,
                status=status,
                detail=data,
                created_at=self.now,
            )
        )
        return data | dict(id=rid, tier=tier, status=status)

    async def stages(self):
        for level, (kind, n) in STAGES.items():
            src = f'stage:{level}'
            if self.m['points'] >= level and src not in self.logs:
                await self.grant(src, kind, n)
                self.result.setdefault('milestones', []).append(level)
                if level == 100:
                    await self.grant('final', 'badge', 1, 4, extra='Золотая звезда')

    async def play(self, path, data):
        action, key, verb = path.split('/')
        day = -1
        if action == 'calendar':
            check(key in DATES)
            day = DATES.index(key)
            check(day not in self.opened, 'Подарок уже открыт')
            check((day == self.day and verb == 'open') or (day < self.day and verb == 'restore'), 'Эта дата недоступна')
            key = 'restore' if verb == 'restore' else 'daily'
        else:
            check(key in SHOP and key != 'restore' and verb == 'buy')
        price = 0
        if key != 'daily':
            _, price, limit, k, v = SHOP[key]
            check(self.used(key) < limit, 'Лимит исчерпан')
            if day == -1:
                check(price == data.get('cost'), 'Цена изменилась')
        src = f'day:{day}' if day >= 0 else f'shop:{key}:{self.used(key)}'
        detail = {}
        tier = 0
        if day >= 0 or key == 'box':
            options = odds(self.history, self.cfg['weights'], self.free, day)
            check(data.get('odds') == digest(options), 'Шансы изменились, проверьте их ещё раз')
            pick = draw(options)
            k, v, tier = pick['kind'], pick['amount'], pick['tier']
            detail = dict(random=True, probability=pick['percent'])
        extra = 0
        if day >= 0:
            extra = 15 + secrets.randbelow(21) + (100 if day == 10 else 0)
            detail.update(day=day, extra=f'+{extra} снежинок и новая игрушка')
        check(self.m['flakes'] >= price, 'Недостаточно снежинок')
        await self.add(src, -price, 5 if day >= 0 else 0, kind=key)
        if extra:
            await self.add('toy:' + str(day), extra, kind='toy')
        self.result['result'] = await self.grant('reward:' + src, k, v, tier, **detail)

    async def apply(self, rid, sid):
        check(type(sid) is int)
        r = (
            await self.db.execute(
                sa.select(rewards)
                .where(rewards.c.user_id == self.uid, rewards.c.id == rid, rewards.c.kind == 'vpn')
                .with_for_update()
            )
        ).first()
        check(r and r.status == 'Выберите подписку', 'Награда недоступна')
        sub = await self.db.scalar(
            sa.select(Subscription)
            .options(sa.orm.lazyload('*'))
            .where(Subscription.id == sid, *eligible(self.uid, self.now))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        check(sub, 'Выберите действующую платную подписку')
        old = sub.end_date
        sub.end_date += timedelta(minutes=r.amount)
        await self.add(
            'apply:' + rid, kind='apply', subscription=sid, old=old.isoformat(), new=sub.end_date.isoformat()
        )
        await self.db.execute(rewards.update().where(rewards.c.id == rid).values(status='Синхронизация'))
        await self.db.execute(
            outbox.insert().values(
                id=rid,
                user_id=self.uid,
                subscription_id=sid,
                attempts=0,
                state='pending',
                created_at=self.now,
                retry_at=self.now,
            )
        )
        await self.db.flush()

    async def reconcile(self, audit_only=False):
        uid = self.uid
        until = datetime.fromisoformat(self.cfg['end']).replace(tzinfo=MSK).astimezone(UTC)
        since = datetime.fromisoformat(self.cfg['start']).replace(tzinfo=MSK).astimezone(UTC)
        friends = list(
            await self.db.scalars(
                sa.select(User.id)
                .where(
                    User.referred_by_id == uid,
                    User.id != uid,
                    User.status == 'active',
                    User.created_at >= since,
                    User.created_at <= self.now,
                    User.created_at < until,
                )
                .order_by(User.created_at, User.id)
            )
        )
        # An inviter who is also downstream of the invited account cannot earn referral rewards.
        ancestor = self.user.referred_by_id
        seen_parents = {uid}
        while ancestor and ancestor not in seen_parents and len(seen_parents) < 32:
            seen_parents.add(ancestor)
            ancestor = await self.db.scalar(sa.select(User.referred_by_id).where(User.id == ancestor))
        if ancestor in seen_parents:
            await self.add('review:cycle', kind='review', reason='referral_cycle')
            friends = []
        for fid in [] if audit_only else friends[:10]:
            await self.add(f'friend:{fid}', 30, 2)
        t, e = Transaction, SubscriptionEvent
        at = sa.func.coalesce(t.completed_at, t.created_at)
        payments = {}
        refunded = set()
        amounts, refunds, remaining = {}, {}, {}
        seen = set()
        ambiguous = set()
        for row in await self.db.execute(
            sa.select(
                t.id,
                t.user_id,
                t.type,
                t.description,
                t.amount_kopeks,
                t.payment_method,
                e.extra,
                e.event_type,
                at.label('at'),
            )
            .outerjoin(e, (e.transaction_id == t.id) & (e.user_id == t.user_id))
            .where(
                t.user_id.in_([uid, *friends]),
                t.is_completed.is_(True),
                at >= since,
                at <= self.now,
                t.type.in_([TransactionType.SUBSCRIPTION_PAYMENT.value, TransactionType.REFUND.value]),
            )
            .order_by(at, t.id)
        ):
            meta = row.extra or {}
            if not isinstance(meta, dict):
                meta = {}
            if row.type == TransactionType.REFUND.value:
                original = meta.get('original_transaction_id')
                if type(original) is int and row.amount_kopeks > 0:
                    ref = (row.user_id, original)
                    if row.id not in seen:
                        refunds[ref] = refunds.get(ref, 0) + row.amount_kopeks
                        seen.add(row.id)
                    if type(meta.get('remaining_days')) is int:
                        remaining[ref] = meta['remaining_days']
                else:
                    ambiguous.add(row.user_id)
                continue
            desc = (row.description or '').lower()
            if row.amount_kopeks >= 0 or row.payment_method in ('test', 'admin', 'manual') or meta.get('test'):
                continue
            if row.event_type not in ('purchase', 'renewal') and not desc.startswith(
                ('покупка тарифа ', 'продление тарифа ', 'продление подписки', 'покупка подписки')
            ):
                continue
            duration = meta.get('extended_days') or meta.get('period_days')
            match = re.search(r'на (\d+) (?:дн|ден)', desc)
            days = duration if type(duration) is int else int(match[1]) if match else 0
            if (row.at if row.at.tzinfo else row.at.replace(tzinfo=UTC)) < until:
                payments[(row.user_id, row.id)] = max(days, payments.get((row.user_id, row.id), 0))
            amounts[(row.user_id, row.id)] = -row.amount_kopeks
        for ref, amount in refunds.items():
            if ref not in amounts:
                continue
            if amount == amounts[ref]:
                refunded.add(ref)
                if ref[0] == uid:
                    for order in await self.db.execute(
                        sa.select(orders).where(orders.c.user_id == uid, orders.c.state == 'paid')
                    ):
                        if order.detail.get('transaction') != ref[1]:
                            continue
                        if self.now < CLAIM:
                            await self.add('refund:' + order.id, kind='refund', bonus=order.detail['bonus'])
                            if order.detail.get('reward'):
                                await self.db.execute(
                                    rewards.update()
                                    .where(rewards.c.id == order.detail['reward'], rewards.c.user_id == uid)
                                    .values(status='Доступен')
                                )
                        await self.db.execute(orders.update().where(orders.c.id == order.id).values(state='refunded'))
            elif amount < amounts[ref] and 0 < remaining.get(ref, 0) <= payments.get(ref, 0):
                payments[ref] = remaining[ref]
            else:
                ambiguous.add(ref[0])
        if ambiguous:
            for owner in ambiguous:
                await self.add(f'review:{owner}', kind='review', reason='refund')
            # Legacy refunds cannot be attributed reliably. Freeze payment-dependent grants pending review.
            return
        paid = {}
        best = 0
        for (owner, tid), days in payments.items():
            if owner in ambiguous or (owner, tid) in refunded:
                continue
            if owner == uid:
                best = max(best, days)
            else:
                paid.setdefault(owner, tid)
        for fid, tid in [] if audit_only else list(paid.items())[:20]:
            await self.add(f'paid:{fid}', 150, 10, transaction=tid)
        count = min(len(paid), 20)
        self.m['friends'] = count
        for n, key, flakes, progress in [(3, 'three', 200, 10), (5, 'fivePaid', 350, 15), (10, 'tenPaid', 700, 25)]:
            if not audit_only and count >= n:
                await self.add(key, flakes, progress)
        for n, days in [(1, 3), (3, 7), (5, 14), (10, 30), (20, 60)]:
            key = f'invite:{n}'
            if not audit_only and count >= n and key not in self.logs:
                await self.grant(key, 'vpn', days * 1440)
        for n, f, p in [(30, 100, 5), (90, 100, 5), (180, 150, 5), (360, 250, 10)]:
            if not audit_only and best >= n:
                await self.add(f'buy:{n}', f, p)
        router = await self.db.scalar(
            sa.select(RouterOrder.id)
            .where(
                RouterOrder.user_id == uid,
                RouterOrder.status.in_(['paid', 'shipped', 'delivered']),
                RouterOrder.paid_at >= since,
                RouterOrder.paid_at <= self.now,
                RouterOrder.paid_at < until,
            )
            .limit(1)
        )
        if router and not audit_only:
            await self.add('router', 500, 20, order=router)
        if audit_only:
            for fid, tid in list(paid.items())[:20]:
                if f'paid:{fid}' not in self.logs:
                    await self.add(f'late:paid:{fid}', kind='review', reason='late_referral', transaction=tid)
            if router and 'router' not in self.logs:
                await self.add('late:router', kind='review', reason='late_router', order=router)
            for days in (30, 90, 180, 360):
                if best >= days and f'buy:{days}' not in self.logs:
                    await self.add(f'late:buy:{days}', kind='review', reason='late_payment', days=days)
        for key, row in list(self.logs.items()):
            if not row:
                continue
            if key.startswith('paid:'):
                valid = int(key[5:]) in list(paid)[:20]
            elif key.startswith('buy:'):
                valid = int(key[4:]) <= best
            elif key == 'router':
                valid = bool(router)
            elif key in ('three', 'fivePaid', 'tenPaid'):
                valid = count >= {'three': 3, 'fivePaid': 5, 'tenPaid': 10}[key]
            else:
                continue
            prefix = 'reverse:' + key + ':'
            changes = [r for k, r in self.logs.items() if k.startswith(prefix)]
            held = bool(len(changes) % 2)
            if valid != held or (audit_only and valid):
                continue
            # Reinstatement only restores the amount previously removed.
            prior = self.logs.get(prefix + str(len(changes) - 1), row)
            delta = -prior.flakes
            await self.add(
                prefix + str(len(changes)),
                max(delta, -self.m['flakes']),
                -prior.detail.get('raw', prior.points),
                kind='review' if self.m['flakes'] + delta < 0 else 'adjust',
                original=key,
            )

        await self.adjust_rewards(count)

    async def adjust_rewards(self, count):
        for p in self.history:
            source = p.get('origin', '')
            if source.startswith('invite:'):
                valid = count >= int(source[7:])
            elif source.startswith('stage:'):
                valid = self.m['points'] >= int(source[6:])
            elif source == 'final':
                valid = self.m['points'] == 100
            else:
                continue
            held = p['status'] == 'Отменено'
            if valid != held:
                continue
            if p['status'] not in ('Выберите подписку', 'Начислено', 'Отменено'):
                await self.add('review:' + source, kind='review', reason='already_used')
                continue
            row = self.logs[source]
            moves = [v for k, v in self.logs.items() if k.startswith('adjust:' + source + ':')]
            factor = 1 if valid else -1
            if self.m['flakes'] + factor * row.flakes < 0 or self.m['bonus'] + factor * row.bonus < 0:
                await self.add('review:' + source, kind='review', reason='already_spent')
                continue
            await self.add(
                f'adjust:{source}:{len(moves)}', flakes=factor * row.flakes, bonus=factor * row.bonus, kind='adjust'
            )
            if row.bonus:
                self.bank['spent'] += factor * (row.bonus // 100)
                self.bank['reserved'] -= factor * (row.bonus // 100)
            status = ('Выберите подписку' if p.get('minutes') else 'Начислено') if valid else 'Отменено'
            await self.db.execute(rewards.update().where(rewards.c.id == p['id']).values(status=status))

    async def task(self, key):
        if key in ('guide', 'faq'):
            await self.add(key, 15, 1)
        elif key == 'channel':
            await self.add(key, 50, 3)
        else:
            check(key in [t[0] for t in TASKS])
            await self.reconcile()
            if not self.done(key):
                self.result['message'] = 'Задание ещё не выполнено'

    def done(self, key):
        if key == 'open':
            return self.day in self.opened
        if key == 'visit':
            return f'visit:{self.day}' in self.logs
        return any(
            (k == key or k.startswith(key + ':'))
            and sum(x.startswith('reverse:' + k + ':') for x in self.logs) % 2 == 0
            for k in self.logs
        )

    async def manage(self, path, data):
        check(self.admin, 'Недостаточно прав', 403)
        if path == 'admin/retry':
            await self.db.execute(
                outbox.update().where(outbox.c.state == 'failed').values(state='pending', retry_at=self.now, attempts=0)
            )
            await self.db.execute(
                outbox.update()
                .where(outbox.c.state == 'notify_failed')
                .values(state='notify', retry_at=self.now, attempts=0)
            )
            await self.add('retry:' + str(uuid4()), kind='audit')
            return
        cfg = self.cfg.copy()
        if path in ('admin/config', 'admin/draft', 'admin/validate'):
            raw = data.get('config')
            check(isinstance(raw, dict) and raw.get('version') == cfg['version'], 'Настройки уже изменились')
            cfg.update({k: raw.get(k) for k in DEFAULT})
            check(
                type(cfg['enabled']) is bool
                and type(cfg['budget']) is int
                and (self.bank['spent'] + self.bank['reserved']) <= cfg['budget'] <= 20000000,
                'Проверьте бюджет и резервы',
            )
            check(not cfg['enabled'] or cfg['budget'] >= 50, 'Бюджет не утверждён')
            w = cfg['weights']
            check(
                isinstance(w, list)
                and len(w) == 5
                and all(type(i) in (float, int) and 0 < i <= 100 for i in w)
                and abs(sum(w) - 100) < 0.00001,
                'Сумма весов должна быть 100%',
            )
            try:
                start, end = [datetime.fromisoformat(cfg[k]).replace(tzinfo=MSK) for k in ('start', 'end')]
            except (TypeError, ValueError):
                raise HTTPException(422, 'Проверьте даты') from None
            check(
                START <= start < end <= END and (self.now < START or cfg['start'] == self.cfg['start']),
                'Даты должны быть в пределах календаря',
            )
        else:
            cfg['enabled'] = False
        if path in ('admin/draft', 'admin/validate'):
            clean = {k: cfg[k] for k in DEFAULT}
            if path == 'admin/validate':
                self.result['validated'] = clean
                return
            cfg = self.cfg | dict(draft=clean)
            cfg['draft']['version'] = self.cfg['version'] + 1
        else:
            cfg.pop('draft', None)
        cfg['version'] = self.cfg['version'] + 1
        await self.db.execute(
            rules.insert().values(config=cfg, version=cfg['version'], author=self.uid, created_at=self.now)
        )
        self.cfg = cfg

    async def execute(self, path, data, key):
        if path.startswith('admin/'):
            check(self.admin, 'Недостаточно прав', 403)
        if path == 'tasks/channel/verify':
            prior = (await self.db.execute(sa.select(ops).where(ops.c.user_id == self.uid, ops.c.key == key))).first()
            if prior:
                check(prior.signature == digest([path, data]))
                return prior.result
            check(active(await config(self.db), self.now), 'Событие недоступно')
            from app.services.channel_subscription_service import channel_subscription_service as channels

            required = await channels.get_required_channels() if self.user.telegram_id else []
            if required:
                for channel in required:
                    confirmed = (
                        await channels._rate_limited_check(self.user.telegram_id, channel['channel_id'])
                        if channels.bot
                        else None
                    )
                    if confirmed is None:
                        check(
                            await self.db.scalar(
                                sa.select(interactions.c.event_id)
                                .where(
                                    interactions.c.user_id == self.uid,
                                    interactions.c.source == 'rules',
                                    interactions.c.kind == 'view',
                                )
                                .limit(1)
                            ),
                            'Проверка канала недоступна. Откройте правила и повторите проверку',
                        )
                        break
                    check(confirmed, 'Подписка на канал пока не подтверждена')
        await self.load(True)
        self.before_spent = self.bank['spent']
        sig = digest([path, data])
        prev = (await self.db.execute(sa.select(ops).where(ops.c.user_id == self.uid, ops.c.key == key))).first()
        if prev:
            check(prev.signature == sig, 'Ключ уже использован для другой операции')
            return prev.result
        if path.startswith('admin/'):
            await self.manage(path, data)
        elif path == 'reconcile' and END <= self.now < CLAIM:
            await self.reconcile(audit_only=True)
        elif path.startswith('rewards/'):
            check(
                self.m['started'] and START <= self.now < CLAIM and not settings.WINTER_2027_DISABLED, 'Выдача закрыта'
            )
            await self.apply(path.split('/')[1], data.get('subscriptionId'))
        else:
            check(active(self.cfg, self.now), 'Событие недоступно')
            if path == 'story-view':
                check(not self.m['started'] and self.m['views'] < 3, 'История уже просмотрена')
                self.m['views'] += 1
            else:
                if path == 'start' and not self.m['started']:
                    check(self.free >= 50, 'Набор участников приостановлен')
                    self.bank['reserved'] += 50
                    self.m.update(started=True, created_at=self.now)
                    await self.add('start', 50, 2)
                check(self.m['started'], 'Сначала начните событие')
                if path in ('start', 'visit'):
                    await self.add(f'visit:{self.day}', 5, 1)
                    visits = sum(k.startswith('visit:') for k in self.logs)
                    if visits >= 5:
                        await self.add('five', 30, 2)
                    if visits >= 10:
                        await self.add('ten', 50, 3)
                    await self.reconcile()
                elif path.startswith('tasks/'):
                    await self.task(path.split('/')[1])
                elif path == 'reconcile':
                    await self.reconcile()
                else:
                    await self.play(path, data)
                await self.stages()
        if path == 'reconcile' and all(v is not None for v in self.logs.values()):
            return self.result
        if path not in ('reconcile', 'admin/validate'):
            self.m['last_seen'] = self.now
        if self.cfg['budget'] and self.bank['spent'] > self.before_spent:
            for n in (70, 85, 95):
                if self.bank['spent'] * 100 >= n * self.cfg['budget']:
                    import logging

                    if self.before_spent * 100 < n * self.cfg['budget']:
                        logging.getLogger(__name__).warning('Winter bonus budget reached %s%%', n)
        await self.db.execute(members.update().where(members.c.user_id == self.uid).values(**self.m))
        if self.original_bank != self.bank:
            await self.db.execute(budget.update().where(budget.c.id == 1).values(**self.bank))
        await self.db.execute(
            ops.insert().values(user_id=self.uid, key=key, signature=sig, result=self.result, created_at=self.now)
        )
        return self.result

    async def state(self):
        await self.load()
        m = self.m
        now = self.now.astimezone(MSK)
        live = active(self.cfg, now)
        decor = settings.WINTER_2027_DECOR and now >= START and not settings.WINTER_2027_DISABLED
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        for k in ('start', 'end'):
            boundary = datetime.fromisoformat(self.cfg[k]).replace(tzinfo=MSK)
            if now < boundary < midnight:
                midnight = boundary
        state = dict(
            version=self.cfg['version'],
            start=self.cfg['start'],
            end=self.cfg['end'],
            claimUntil=CLAIM.isoformat(),
            active=live,
            day=self.day,
            now=int(now.timestamp() * 1000),
            next=int(midnight.timestamp() * 1000),
            snow=decor and now < datetime(2027, 3, 1, tzinfo=MSK),
            hat=decor and now < CLAIM - timedelta(days=1),
            opened=self.opened,
            restored=self.restored,
            history=self.history,
            subscriptions=[],
            shop=[],
            tasks=[],
            chances=[],
            invite=settings.get_referral_link(self.user.referral_code) if self.user.referral_code else '',
            **{k: m[k] for k in ('flakes', 'points', 'friends', 'views', 'started', 'bonus')},
        )
        if now >= CLAIM:
            state['bonus'] = 0
            for p in self.history:
                if p['status'] in ('Выберите подписку', 'Доступен'):
                    p['status'] = 'Срок истёк'
        elif m['started']:
            state['subscriptions'] = [
                dict(id=s.id, title=f'Подписка №{s.id}', until=s.end_date.isoformat())
                for s in await self.db.execute(
                    sa.select(Subscription.id, Subscription.end_date).where(*eligible(self.uid, self.now))
                )
            ]
        if live:
            patterns = {i: odds(self.history, self.cfg['weights'], self.free, i) for i in (-1, 3, 9)}
            options = {d: patterns[9 if i in (9, 10) else 3 if i in (3, 14) else -1] for i, d in enumerate(DATES)}
            options['box'] = patterns[-1]
            state.update(
                chances=options[DATES[self.day]],
                oddsBySource=options,
                tokens={k: digest(v) for k, v in options.items()},
            )
            state['shop'] = [
                dict(
                    sku=sku,
                    title=name,
                    cost=price,
                    left=0 if sku == 'bonus' and self.free < 50 else limit - self.used(sku),
                    limit=limit,
                )
                for sku, (name, price, limit, _, _) in SHOP.items()
            ]
            for key, name, bonus, group in TASKS:
                task = dict(id=key, title=name, bonus=bonus, group=group, done=self.done(key))
                if key in ('faq', 'guide'):
                    task['to'] = '/info' if key == 'faq' else '/connection'
                if key == 'channel':
                    from app.services.channel_subscription_service import channel_subscription_service as channels

                    required = await channels.get_required_channels() if self.user.telegram_id else []
                    if not required:
                        task['title'] = 'Прочитать правила события'
                    elif (required[0].get('channel_link') or '').startswith('https://t.me/'):
                        task['link'] = required[0]['channel_link']
                state['tasks'].append(task)
        if self.admin:
            count = await self.db.scalar(
                sa.select(sa.func.count()).select_from(members).where(members.c.started.is_(True))
            )
            pending = await self.db.scalar(
                sa.select(sa.func.count()).select_from(outbox).where(outbox.c.state != 'done')
            )
            log = [
                f'v{r.version} · #{r.author} · {"вкл" if r.config["enabled"] else "выкл"}'
                for r in await self.db.execute(sa.select(rules).order_by(rules.c.version.desc()).limit(15))
            ]
            state['admin'] = dict(
                **self.cfg,
                participants=count,
                pending=pending,
                reserved=self.bank['reserved'],
                spent=self.bank['spent'],
                log=log,
                stats=[f'Резерв {self.bank["reserved"]} ₽', f'Доступно {self.free} ₽'],
            )
        return state


TASKS = [
    ['visit', 'Зайти в кабинет', '5 ❄ и +1%', 'Каждый день'],
    ['open', 'Открыть подарок', '15–35 ❄ и +5%', 'Каждый день'],
    ['start', 'Начать ивент', '50 ❄ и +2%', 'Один раз'],
    ['channel', 'Подписаться на канал', '50 ❄ и +3%', 'Один раз'],
    ['faq', 'Открыть FAQ', '15 ❄ и +1%', 'Один раз'],
    ['guide', 'Открыть инструкцию', '15 ❄ и +1%', 'Один раз'],
    ['five', 'Зайти 5 дней', '30 ❄ и +2%', 'Один раз'],
    ['ten', 'Зайти 10 дней', '50 ❄ и +3%', 'Один раз'],
    ['friend', 'Пригласить друга', '30 ❄ и +2%', 'Приглашения'],
    ['paid', 'Друг купил подписку', '150 ❄ и +10%', 'Приглашения'],
    ['three', '3 оплаты друзей', '200 ❄ и +10%', 'Приглашения'],
    ['fivePaid', '5 оплат друзей', '350 ❄ и +15%', 'Приглашения'],
    ['tenPaid', '10 оплат друзей', '700 ❄ и +25%', 'Приглашения'],
    ['buy', 'Продлить подписку', '100–600 ❄ и +5–25%', 'Покупки'],
    ['router', 'Купить роутер', '500 ❄ и +20%', 'Покупки'],
]
