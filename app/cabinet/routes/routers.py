from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.dependencies import get_cabinet_db, get_current_admin_user, get_current_cabinet_user
from app.config import settings
from app.database.models import RouterOrder, RouterStoryView, User
from app.services import cdek
from app.services.payment.payer_identity import resolve_user_payer
from app.services.platega_service import PlategaService
from app.services.rbac_bootstrap_service import is_user_admin_by_env
from app.services.router_sales import PRODUCTS, enabled, methods, notify, settle


router = APIRouter(prefix='/routers', tags=['Triton Routers'])
DB = Annotated[AsyncSession, Depends(get_cabinet_db)]
Buyer = Annotated[User, Depends(get_current_cabinet_user)]


async def manager(user: Annotated[User, Depends(get_current_admin_user)]):
    if not is_user_admin_by_env(user).is_admin:
        raise HTTPException(403)
    return user


def available():
    if not enabled():
        raise HTTPException(503, 'Продажи временно приостановлены')


async def views(db, uid):
    return await db.scalar(select(func.count()).select_from(RouterStoryView).filter_by(user_id=uid))


@router.get('')
async def catalog(db: DB, user: Buyer):
    return {
        'enabled': enabled(),
        'methods': methods(),
        'manager': is_user_admin_by_env(user).is_admin,
        'views': await views(db, user.id),
        'products': [{'sku': sku, 'model': p[0], 'rub': p[1]} for sku, p in PRODUCTS.items()],
    }


@router.put('/views/{visit}')
async def viewed(visit: UUID, db: DB, user: Buyer):
    available()
    uid = user.id
    await db.scalar(select(User.id).filter_by(id=uid).with_for_update())
    count = await views(db, uid)
    if count < 3 and not await db.get(RouterStoryView, (uid, str(visit))):
        db.add(RouterStoryView(user_id=uid, visit=str(visit)))
        await db.commit()
        count += 1
    return {'views': count}


@router.get('/cities')
async def cities(country: cdek.Country, q: Annotated[str, Query(min_length=2, max_length=80)], user: Buyer):
    available()
    if len(q.strip()) < 2:
        raise HTTPException(422)
    return await cdek.cities(country, q)


@router.get('/points')
async def points(country: cdek.Country, city: Annotated[int, Query(gt=0)], user: Buyer):
    available()
    return await cdek.points(country, city)


async def total_price(country, city, sku):
    delivery = await cdek.delivery_rub(country, city, sku)
    total = PRODUCTS[sku][1] + delivery
    if not settings.PLATEGA_MIN_AMOUNT_KOPEKS <= total * 100 <= settings.PLATEGA_MAX_AMOUNT_KOPEKS:
        raise HTTPException(422, 'Сумма вне лимитов оплаты. Обратитесь в поддержку.')
    return {'delivery_rub': delivery, 'total_rub': total}


@router.get('/quote')
async def quote(
    country: cdek.Country, city: Annotated[int, Query(gt=0)], sku: Literal['light', 'standard', 'titan'], user: Buyer
):
    available()
    return await total_price(country, city, sku)


class Checkout(BaseModel):
    total_rub: int = Field(gt=0, strict=True)
    id: UUID
    method: Literal[2, 11]
    sku: Literal['light', 'standard', 'titan']
    recipient: str = Field(min_length=3, max_length=150)
    phone: str = Field(pattern=r'^\+[1-9][0-9]{8,14}$')
    country: cdek.Country
    city: int = Field(gt=0)
    pickup: str = Field(min_length=1, max_length=64)

    @field_validator('recipient')
    @classmethod
    def full_name(cls, value):
        if (
            len(value.split()) < 2
            or not all(c.isalpha() or c in " -'’" for c in value)
            or any(not any(c.isalpha() for c in part) for part in value.split())
        ):
            raise ValueError('Укажите фамилию и имя')
        return ' '.join(value.split())


def public(o, private=False):
    data = {
        k: getattr(o, k)
        for k in (
            'id',
            'sku',
            'rub',
            'delivery_rub',
            'country',
            'address',
            'pickup',
            'status',
            'created',
            'paid_at',
            'tracking',
        )
    }
    if private:
        data.update(recipient=o.recipient, phone=o.phone, user_id=o.user_id, notified=o.notified)
    else:
        data.update(pay_url=o.pay_url)
    return data


@router.get('/orders')
async def orders(db: DB, user: Buyer):
    result = await db.scalars(select(RouterOrder).filter_by(user_id=user.id).order_by(RouterOrder.created.desc()))
    return [public(o) for o in result]


async def invoice(db, order):
    if order.status != 'pending' or order.pay_url:
        return public(order)
    if datetime.now(UTC) - order.created > timedelta(hours=23):
        raise HTTPException(409, 'Срок создания счёта истёк. Напишите в поддержку.')
    base = settings._normalized_cabinet_url()
    if order.method not in methods():
        raise HTTPException(409, 'Способ оплаты недоступен')
    result = await PlategaService().create_payment(
        payer=await resolve_user_payer(db, order.user_id),
        payment_method=order.method,
        amount=order.rub,
        currency='RUB',
        description=f'Triton Router {order.sku.title()} Cudy {PRODUCTS[order.sku][0]}, СДЭК {order.delivery_rub} руб.',
        payload=f'router:{order.id}',
        return_url=f'{base}/routers/orders' if base else settings.get_platega_return_url(),
        failed_url=f'{base}/routers/orders' if base else settings.get_platega_failed_url(),
    )
    tx = (result or {}).get('transactionId') or (result or {}).get('id')
    url = PlategaService.parse_redirect_url(result)
    if not tx or not url or not url.startswith('https://'):
        raise HTTPException(502, 'Счёт пока недоступен. Повторите попытку в разделе «Мои заказы».')
    order.payment_id = str(tx)
    order.pay_url = url
    data = public(order)
    await db.commit()
    return data


@router.post('/orders')
async def checkout(body: Checkout, db: DB, user: Buyer):
    available()
    if body.method not in methods():
        raise HTTPException(422, 'Выберите способ оплаты')
    uid, key = user.id, str(body.id)
    data = body.model_dump(exclude={'id', 'total_rub'})
    points_list = await cdek.points(body.country, body.city)
    address = next((p['name'] for p in points_list if p['id'] == body.pickup), None)
    if not address:
        raise HTTPException(422, 'Выберите действующий ПВЗ')
    previous = await db.get(RouterOrder, key)
    price = None if previous else await total_price(body.country, body.city, body.sku)
    await db.scalar(select(User.id).filter_by(id=uid).with_for_update())
    order = await db.get(RouterOrder, key, with_for_update=True)
    if order:
        if order.user_id != uid or body.total_rub != order.rub or any(getattr(order, k) != v for k, v in data.items()):
            raise HTTPException(409, 'Обновите форму заказа')
    else:
        if not price or body.total_rub != price['total_rub']:
            raise HTTPException(409, 'Стоимость изменилась. Проверьте новую сумму и подтвердите заказ ещё раз.')
        pending = await db.scalar(
            select(func.count())
            .select_from(RouterOrder)
            .filter_by(user_id=uid, status='pending')
            .where(RouterOrder.created > datetime.now(UTC) - timedelta(hours=1))
        )
        if pending >= 5:
            raise HTTPException(409, 'У вас уже 5 неоплаченных заказов. Откройте «Мои заказы».')
        order = RouterOrder(
            **data, id=key, user_id=uid, address=address, rub=price['total_rub'], delivery_rub=price['delivery_rub']
        )
        db.add(order)
        await db.commit()
        order = await db.get(RouterOrder, key, with_for_update=True, populate_existing=True)
    return await invoice(db, order)


@router.post('/orders/{key}/check')
async def check(key: UUID, db: DB, user: Buyer):
    o = await db.scalar(select(RouterOrder).filter_by(id=str(key), user_id=user.id).with_for_update())
    if not o:
        raise HTTPException(404)
    if o.status == 'pending':
        if not o.payment_id:
            available()
            return await invoice(db, o)
        info = await PlategaService().get_transaction(o.payment_id)
        if not info or not await settle(db, o.payment_id, info):
            raise HTTPException(502, 'Не удалось подтвердить статус. Повторите позже.')
        await db.refresh(o)
    return public(o)


@router.get('/admin', dependencies=[Depends(manager)])
async def queue(db: DB, offset: Annotated[int, Query(ge=0)] = 0):
    rows = await db.scalars(
        select(RouterOrder)
        .where(RouterOrder.paid_at.is_not(None))
        .order_by(RouterOrder.paid_at.desc())
        .offset(offset)
        .limit(50)
    )
    return [public(o, True) for o in rows]


class Dispatch(BaseModel):
    status: Literal['packing', 'shipped', 'ready', 'delivered', 'returned']
    tracking: str | None = Field(default=None, pattern=r'^\d{6,32}$')


NEXT = {
    'paid': {'packing'},
    'packing': {'shipped'},
    'shipped': {'ready', 'delivered', 'returned'},
    'ready': {'delivered', 'returned'},
    'delivered': {'returned'},
}


@router.patch('/admin/{key}', dependencies=[Depends(manager)])
async def dispatch(key: UUID, body: Dispatch, db: DB):
    o = await db.get(RouterOrder, str(key), with_for_update=True)
    if not o or body.status not in NEXT.get(o.status, set()):
        raise HTTPException(409, 'Обновите список заказов')
    if body.status == 'shipped':
        if not body.tracking:
            raise HTTPException(422, 'Укажите номер накладной')
        o.tracking = body.tracking
    o.status = body.status
    await db.commit()
    return {'ok': True}


@router.post('/admin/{key}/report', dependencies=[Depends(manager)])
async def report(key: UUID, db: DB):
    if not await db.get(RouterOrder, str(key)):
        raise HTTPException(404)
    if not await notify(db, str(key)):
        raise HTTPException(502, 'Не удалось отправить отчёт')
    return {'ok': True}
