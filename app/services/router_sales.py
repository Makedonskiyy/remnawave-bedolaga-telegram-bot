import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import structlog
from aiogram import Bot
from sqlalchemy import select

from app.config import settings
from app.database.models import RouterOrder, User


logger = structlog.get_logger(__name__)
PRODUCTS = {'light': ('WR3000', 5000), 'standard': ('TR3000', 8000), 'titan': ('WR6500H', 9990)}


def methods():
    return [m for m in settings.get_platega_active_methods() if m in (2, 11)]


def enabled():
    return bool(
        settings.ROUTER_SALES_ENABLED
        and settings.CDEK_CLIENT_ID
        and settings.CDEK_CLIENT_SECRET
        and settings.is_platega_enabled()
        and methods()
        and settings.PLATEGA_CURRENCY == 'RUB'
        and settings.PLATEGA_MIN_AMOUNT_KOPEKS <= 500000
        and settings.PLATEGA_MAX_AMOUNT_KOPEKS >= 999000
        and (settings.ADMIN_REPORTS_CHAT_ID or settings.ADMIN_NOTIFICATIONS_CHAT_ID)
    )


async def notify(db, order_id):
    order = await db.scalar(
        select(RouterOrder).filter_by(id=order_id).with_for_update().execution_options(populate_existing=True)
    )
    if order.notified or not order.paid_at:
        return True
    reports = settings.ADMIN_REPORTS_CHAT_ID
    topic = (
        settings.ADMIN_REPORTS_TOPIC_ID
        if reports
        else (settings.ADMIN_NOTIFICATIONS_PURCHASES_TOPIC_ID or settings.ADMIN_NOTIFICATIONS_TOPIC_ID)
    )
    tg_id = await db.scalar(select(User.telegram_id).where(User.id == order.user_id))
    try:
        async with asyncio.timeout(6), Bot(token=settings.BOT_TOKEN) as bot:
            await bot.send_message(
                chat_id=reports or settings.ADMIN_NOTIFICATIONS_CHAT_ID,
                message_thread_id=topic,
                text=(
                    f'📦 Оплачен Triton Router · {order.id[:8]}\nCudy {PRODUCTS[order.sku][0]} · {order.rub} ₽\n'
                    f'Кабинет {order.user_id} · Telegram {tg_id or "не привязан"}\n'
                    f'СДЭК · {order.delivery_rub} ₽ · {order.country} · {order.pickup}\nКонтакты в кабинете → Triton Routers → Все заказы'
                ),
            )
    except Exception as exc:
        logger.warning('Router report failed', order=order_id, reason=type(exc).__name__)
        await db.rollback()
        return False
    order.notified = True
    await db.commit()
    return True


async def handle_router_callback(db, transaction_id):
    from app.services.platega_service import PlategaService

    key = await db.scalar(select(RouterOrder.id).filter_by(payment_id=transaction_id))
    if not key:
        return None
    remote = await PlategaService().get_transaction(transaction_id)
    if not remote:
        return False
    return await settle(db, transaction_id, remote)


async def settle(db, transaction_id, remote):
    """Use only the authenticated Platega status response."""
    order = await db.scalar(
        select(RouterOrder)
        .filter_by(payment_id=transaction_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    details = remote.get('paymentDetails') or remote
    status = remote.get('status')
    if (
        not order
        or not transaction_id
        or (remote.get('id') or remote.get('transactionId')) != transaction_id
        or details.get('currency') != 'RUB'
        or not isinstance(details.get('amount'), (int, float, str))
        or remote.get('payload') not in (None, '', f'router:{order.id}')
    ):
        return False
    try:
        if Decimal(str(details['amount'])) != order.rub:
            return False
    except ArithmeticError:
        return False
    key = order.id
    if status == 'CHARGEBACK':
        order.status = 'chargeback'
        order.pay_url = None
    elif order.status == 'pending':
        if status in ('CANCELED', 'EXPIRED', 'FAILED', 'CANCELLED'):
            order.status = 'canceled'
            order.pay_url = None
        elif status == 'CONFIRMED':
            order.status = 'paid'
            order.paid_at = datetime.now(UTC)
            order.pay_url = None
        elif status not in ('PENDING', 'INPROGRESS'):
            return False
    needs_notice = bool(order.paid_at and not order.notified and order.status != 'chargeback')
    await db.commit()
    return await notify(db, key) if needs_notice else True
