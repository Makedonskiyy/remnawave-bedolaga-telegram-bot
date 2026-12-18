"""Read-only annual recap. Only the invitation/completion markers are mutable."""

import asyncio
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta, timezone
from hashlib import sha256

import structlog
from sqlalchemy import func, select

from app.config import settings
from app.database.crud.transaction import ADDON_DESCRIPTION_PATTERNS
from app.database.models import Subscription, SubscriptionEvent, Transaction, TransactionType
from app.utils.cache import cache


logger = structlog.get_logger(__name__)
# Moscow UTC+03 throughout the 2026 season, including hosts without tzdata.
MSK = timezone(timedelta(hours=3))
YEAR = 2026
START = datetime(YEAR, 12, 18, tzinfo=MSK)
YEAR_END = datetime(YEAR + 1, 1, 1, tzinfo=MSK)
END = YEAR_END + timedelta(days=1)
JAN = datetime(YEAR, 1, 1, tzinfo=MSK)
LIMIT = asyncio.Semaphore(6)
pending = {}


def available(user, now):
    return bool(
        settings.RECAP_2026_ENABLED
        and START <= now < END
        and user.created_at
        and user.created_at <= now
        and user.created_at < YEAR_END
    )


def local_day(ts):
    return ts.astimezone(MSK).date()


def series_days(stats, first, last):
    """Match node series by date. Never assume a missing observation means zero."""
    labels = stats['categories']
    rows = stats['series']
    if not labels or not rows:
        return {}
    dates = [date.fromisoformat(label[:10]) for label in labels]
    if len(set(dates)) != len(dates):
        raise ValueError('duplicate dates')
    nodes = {}
    for row in rows:
        values = row['data']
        node = row['uuid']
        if not node or len(values) != len(dates) or (node in nodes and nodes[node] != values):
            raise ValueError('ambiguous series')
        nodes[node] = values
    return {
        day: sum(values)
        for day, values in zip(dates, zip(*nodes.values(), strict=True), strict=True)
        if first <= day <= last and all(type(v) is int and v >= 0 for v in values)
    }


def aggregate(first, last, profiles):
    """Use only the last contiguous interval with coverage across all owned subscriptions."""
    daily = {}
    day = last
    while day >= first:
        relevant = [values for since, values in profiles if day >= since]
        if relevant and all(day in values for values in relevant):
            daily[day] = sum(values[day] for values in relevant)
        elif daily:
            break
        day -= timedelta(days=1)
    if not daily or not sum(daily.values()):
        return None, None
    start, through = min(daily), max(daily)
    complete = start == first and through == last
    monthly = [None] * 12
    active = [0] * 12
    for day, value in daily.items():
        i = day.month - 1
        if start.day == 1 or day.month != start.month or complete:
            monthly[i] = (monthly[i] or 0) + value
        active[i] += int(value > 0)
    if through < last and (through + timedelta(days=1)).month == through.month:
        monthly[through.month - 1] = None
    traffic = {
        'from': start.isoformat(),
        'through': through.isoformat(),
        'complete': complete,
        'bytes': sum(daily.values()),
        'monthlyBytes': monthly,
    }
    activity = (
        {'activeDays': sum(active), 'eligibleDays': len(daily), 'monthlyActiveDays': active} if complete else None
    )
    return traffic, activity


async def panel_report(links, first, last, key):
    from app.services.remnawave_service import RemnaWaveService

    try:
        async with asyncio.timeout(9), LIMIT, RemnaWaveService().get_api_client() as api:
            profiles = []
            for panel_id, since in links:
                stats = await api.get_bandwidth_stats_user(panel_id, since.isoformat(), last.isoformat())
                daily = series_days(stats, since, last)
                if not daily:
                    return None, None
                profiles.append((since, daily))
            result = aggregate(first, last, profiles)
        if result[0]:
            await cache.set(key, result, expire=300)
        return result
    except Exception as exc:
        logger.warning('recap_panel_unavailable', reason=type(exc).__name__)
        return None, None


async def traffic_for(uid, links, first, last):
    if not links or any(not pid for pid, _ in links):
        return None, None
    fingerprint = sha256(repr((links, first, last)).encode()).hexdigest()
    key = f'recap:v1:{YEAR}:{uid}:{fingerprint}'
    hit = await cache.get(key)
    if hit:
        return hit
    if key not in pending:
        task = asyncio.create_task(panel_report(links, first, last, key))
        pending[key] = task
        task.add_done_callback(lambda _: pending.pop(key, None))
    return await asyncio.shield(pending[key])


async def payments_for(db, uid, now):
    # Read transactions and evidence in a single statement. Never sum the event rows.
    t, e = Transaction, SubscriptionEvent
    when = func.coalesce(t.completed_at, t.created_at)
    rows = await db.execute(
        select(t.id, t.type, t.amount_kopeks, t.original_price_kopeks, t.description, e.event_type, e.extra)
        .outerjoin(e, (e.transaction_id == t.id) & (e.user_id == uid))
        .where(
            t.user_id == uid,
            t.is_completed.is_(True),
            when >= JAN,
            when < min(now, YEAR_END).astimezone(UTC),
            t.type.in_([TransactionType.SUBSCRIPTION_PAYMENT.value, TransactionType.REFUND.value]),
        )
    )
    purchases = {}
    unclassified = set()
    refunds = defaultdict(int)
    seen = {}
    for tid, kind, amount, original, desc, event, extra in rows:
        meta = extra if isinstance(extra, dict) else {}
        if kind == TransactionType.REFUND.value:
            # There is no universal FK from legacy refunds to purchases.
            source = meta.get('original_transaction_id')
            if type(source) is not int or amount <= 0:
                return None
            if tid in seen and seen[tid] != source:
                return None
            if tid not in seen:
                refunds[source] += amount
                seen[tid] = source
            continue
        description = (desc or '').lower()
        if original is None and any(pattern.strip('%') in description for pattern in ADDON_DESCRIPTION_PATTERNS):
            continue
        if amount > 0:
            return None
        if not amount:
            continue
        if (
            original is None
            and event not in ('purchase', 'renewal')
            and not description.startswith(
                ('покупка тарифа ', 'продление подписки', 'покупка подписки', 'активация суточного тарифа')
            )
        ):
            unclassified.add(tid)
            continue
        if meta.get('bonus_kopeks') or meta.get('bonus_amount_kopeks'):
            return None
        purchases[tid] = (-amount, original)
    if not purchases or refunds.keys() - purchases.keys() or unclassified - purchases.keys():
        return None
    spent = saved = 0
    known = True
    for tid, (paid, original) in purchases.items():
        refund = refunds[tid]
        if refund > paid:
            return None
        if refund == paid:
            continue
        spent += paid - refund
        if original is None or original < paid or refund:
            known = False
        else:
            saved += original - paid
    return {'spentKopeks': spent, 'savedKopeks': saved if known else None} if spent else None


async def build_report(db, user, now):
    uid = user.id
    joined = local_day(user.created_at)
    now = min(now, YEAR_END)
    first, last = max(joined, JAN.date()), min(local_day(now), YEAR_END.date() - timedelta(days=1))
    links = []
    rows = await db.execute(
        select(Subscription.remnawave_id, Subscription.created_at)
        .where(Subscription.user_id == uid)
        .order_by(Subscription.id)
    )
    for panel_id, created in rows:
        if created and created >= YEAR_END:
            continue
        if not created or created > now:
            links.clear()
            break
        links.append((panel_id, max(first, local_day(created))))
    if not settings.is_multi_tariff_enabled() and getattr(user, 'remnawave_id', None):
        # A legacy panel account may be shared by multiple historical subscription rows.
        links = [(user.remnawave_id, first)]
    elif links:
        seen = {}
        for panel_id, since in links:
            seen[panel_id] = min(since, seen.get(panel_id, since))
        links = list(seen.items())
    payments = await payments_for(db, uid, now)
    # Release the read transaction before waiting for the external panel.
    await db.rollback()
    traffic, activity = await traffic_for(uid, links, first, last)
    return {
        'year': YEAR,
        'asOf': now.astimezone(UTC).isoformat(),
        'joinedOn': joined.isoformat(),
        'tenureDays': (last - joined).days + 1,
        'traffic': traffic,
        'activity': activity,
        'payments': payments,
    }
