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
        values = [
            int(v)
            if (isinstance(v, str) and v.isascii() and v.isdecimal()) or (type(v) is float and v.is_integer())
            else v
            for v in row['data']
        ]
        node = row.get('uuid') or row.get('id')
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
            if any(daily.values()):
                break
            daily.clear()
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
    if len(daily) > 1:
        peak = max(daily, key=daily.get)
        traffic.update(peakDay=peak.isoformat(), peakBytes=daily[peak])
    activity = {'activeDays': sum(active), 'eligibleDays': len(daily), 'monthlyActiveDays': active}
    return traffic, activity


async def read_profiles(api, links, first, last):
    """Bound retries and retain verified observations if another profile is missing."""
    profiles = []
    lifetime = 0
    try:
        async with asyncio.timeout(8):
            for panel_id, since in links:
                if not panel_id:
                    continue
                recent = max(since, last - timedelta(days=29))
                for start in dict.fromkeys((since, recent)):
                    try:
                        async with asyncio.timeout(3):
                            response = await api.get_bandwidth_stats_user(panel_id, start.isoformat(), last.isoformat())
                        daily = series_days(response, start, last)
                        if daily:
                            profiles.append((since, daily))
                            break
                    except Exception as exc:
                        logger.warning('recap_series_failed', reason=type(exc).__name__)
            if not any(any(daily.values()) for _, daily in profiles):
                for panel_id, _ in links:
                    if not panel_id:
                        continue
                    try:
                        async with asyncio.timeout(1.5):
                            profile = await api.get_user_by_id(panel_id)
                        lifetime += max(0, int(profile.lifetime_used_traffic_bytes or 0))
                    except Exception as exc:
                        logger.warning('recap_counter_failed', reason=type(exc).__name__)
    except TimeoutError:
        logger.warning('recap_series_timeout')
    if not profiles:
        return None, None, lifetime or None
    traffic, activity = aggregate(first, last, profiles)
    if traffic and len(profiles) != len(links):
        traffic.update(complete=False, partialProfiles=True)
    return traffic, activity, lifetime or None


async def panel_report(links, first, last, key):
    from app.services.remnawave_service import RemnaWaveService

    try:
        async with asyncio.timeout(10), LIMIT, RemnaWaveService().get_api_client() as api:
            result = await read_profiles(api, links, first, last)
    except Exception as exc:
        logger.warning('recap_panel_unavailable', reason=type(exc).__name__)
        return None, None, None
    if result[0]:
        try:
            await cache.set(key, result, expire=300 if result[0]['complete'] else 60)
        except Exception as exc:
            logger.warning('recap_cache_unavailable', reason=type(exc).__name__)
    return result


async def traffic_for(uid, links, first, last):
    if not any(pid for pid, _ in links):
        return None, None, None
    fingerprint = sha256(repr((links, first, last)).encode()).hexdigest()
    key = f'recap:v2:{YEAR}:{uid}:{fingerprint}'
    try:
        hit = await cache.get(key)
        if hit:
            return hit
    except Exception as exc:
        logger.warning('recap_cache_unavailable', reason=type(exc).__name__)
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
                (
                    'покупка тарифа ',
                    'продление тарифа ',
                    'продление подписки',
                    'покупка подписки',
                    'активация суточного тарифа',
                )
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
    plans = []
    rows = await db.execute(
        select(Subscription.remnawave_id, Subscription.created_at)
        .where(Subscription.user_id == uid)
        .order_by(Subscription.id)
    )
    for panel_id, created in rows:
        if created and created >= YEAR_END:
            continue
        if not created or created > now:
            links.append((None, first))
            continue
        if JAN <= created < YEAR_END:
            plans.append(local_day(created))
        links.append((panel_id, max(first, local_day(created))))
    if getattr(user, 'remnawave_id', None) and (
        not settings.is_multi_tariff_enabled() or not any(pid for pid, _ in links)
    ):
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
    traffic, activity, lifetime = await traffic_for(uid, links, first, last)
    return {
        'year': YEAR,
        'asOf': now.astimezone(UTC).isoformat(),
        'joinedOn': joined.isoformat(),
        'firstPlanOn': min(plans).isoformat() if plans else None,
        'lifetimeBytes': lifetime,
        'tenureDays': (last - joined).days + 1,
        'traffic': traffic,
        'activity': activity,
        'payments': payments,
    }
