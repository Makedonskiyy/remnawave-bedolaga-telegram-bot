from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cabinet.routes import routers as api
from app.database.models import RouterOrder, RouterStoryView
from app.services import router_sales as sales
from app.services.payment.platega import PlategaPaymentMixin


@pytest.mark.asyncio
async def test_router_lifecycle(monkeypatch):
    from tests.fixtures.sqlite_memory import ensure_real_aiosqlite

    ensure_real_aiosqlite(monkeypatch)
    engine = create_async_engine('sqlite+aiosqlite://')
    async with engine.begin() as conn:
        await conn.execute(text('CREATE TABLE users (id INTEGER PRIMARY KEY, telegram_id INTEGER)'))
        await conn.execute(text('INSERT INTO users VALUES (1,42),(2,43)'))
        for table in (RouterOrder, RouterStoryView):
            await conn.run_sync(table.__table__.create)
    monkeypatch.setattr(api, 'enabled', lambda: True)
    monkeypatch.setattr(api, 'methods', lambda: [2, 11])
    monkeypatch.setattr(api, 'resolve_user_payer', AsyncMock(return_value=None))
    monkeypatch.setattr(api.cdek, 'points', AsyncMock(return_value=[{'id': 'PVZ', 'name': 'Москва'}]))
    create = AsyncMock(return_value={'transactionId': 'tx', 'redirect': 'https://example.test/pay'})
    monkeypatch.setattr(api.PlategaService, 'create_payment', create)
    buyer = SimpleNamespace(id=1)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        visit = uuid4()
        for index, key in enumerate([visit, visit, uuid4(), uuid4(), uuid4()]):
            assert (await api.viewed(key, db, buyer))['views'] == [1, 1, 2, 3, 3][index]
        body = api.Checkout(
            id=uuid4(),
            sku='titan',
            total_rub=9990,
            method=2,
            recipient='Иван Иванов',
            phone='+79990000000',
            country='RU',
            city=44,
            pickup='PVZ',
        )
        for change in ({'method': 13}, {'pickup': 'tampered'}):
            with pytest.raises(HTTPException):
                await api.checkout(body.model_copy(update=change), db, buyer)
        for _ in range(2):
            assert (await api.checkout(body, db, buyer))['rub'] == 9990
        create.assert_awaited_once()
        calc = AsyncMock(return_value={'total_sum': 754.1, 'currency': 'RUB'})
        monkeypatch.setattr(api.cdek, '_get', calc)
        foreign = body.model_copy(update={'country': 'KZ', 'city': 4756, 'id': uuid4()})
        with pytest.raises(HTTPException) as changed:
            await api.checkout(foreign, db, buyer)
        assert changed.value.status_code == 409
        create.assert_awaited_once()
        assert create.await_args.kwargs['currency'] == 'RUB'
        assert create.await_args.kwargs['amount'] == 9990
        assert await api.orders(db, SimpleNamespace(id=2)) == []
        with pytest.raises(HTTPException):
            await api.check(body.id, db, SimpleNamespace(id=2))
        with pytest.raises(HTTPException):
            await api.dispatch(body.id, api.Dispatch(status='packing'), db)
        remote = {'id': 'tx', 'paymentDetails': {'currency': 'RUB', 'amount': 9990}, 'status': 'CONFIRMED'}
        for currency, amount in [('USD', 9990), ('RUB', 1)]:
            assert not await sales.settle(
                db, 'tx', dict(remote, paymentDetails={'amount': amount, 'currency': currency})
            )
        assert (await api.orders(db, buyer))[0]['status'] == 'pending'
        monkeypatch.setattr(api.PlategaService, 'get_transaction', AsyncMock(return_value=remote))
        bot = AsyncMock()
        monkeypatch.setattr(sales, 'Bot', lambda **kw: bot)
        import app.services.payment_service as module

        monkeypatch.setattr(module, 'get_platega_payment_by_transaction_id', AsyncMock(return_value=None))
        for _ in range(2):
            assert await PlategaPaymentMixin().process_platega_webhook(db, {'id': 'tx', 'status': 'CONFIRMED'})
        bot.__aenter__.return_value.send_message.assert_awaited_once()
        assert (await api.orders(db, buyer))[0]['status'] == 'paid'
        await api.dispatch(body.id, api.Dispatch(status='packing'), db)
        with pytest.raises(HTTPException):
            await api.dispatch(body.id, api.Dispatch(status='shipped'), db)
        await api.dispatch(body.id, api.Dispatch(status='shipped', tracking='1234567'), db)
        await api.dispatch(body.id, api.Dispatch(status='ready'), db)
        await api.dispatch(body.id, api.Dispatch(status='delivered'), db)
        assert (await api.orders(db, buyer))[0]['status'] == 'delivered'
        create.return_value = {'transactionId': 'tx2', 'redirect': 'https://example.test/2'}
        result = await api.checkout(foreign.model_copy(update={'total_rub': 10745}), db, buyer)
        assert result['delivery_rub'] == 755 and create.await_args.kwargs['amount'] == 10745
        assert calc.await_args.kwargs['body']['to_location'] == {'code': 4756}
        calc.return_value = {'total_sum': 900, 'currency': 'KZT'}
        with pytest.raises(HTTPException):
            await api.total_price('KZ', 4756, 'titan')
        assert await api.total_price('RU', 44, 'light') == {'total_rub': 5000, 'delivery_rub': 0}
    await engine.dispose()


@pytest.mark.asyncio
async def test_cdek_filters(monkeypatch):
    location = {'country_code': 'RU', 'city_code': 44, 'city': 'Москва', 'address': 'Тест'}

    def point(loc):
        return {'type': 'PVZ', 'location': loc, 'code': 'X'}

    monkeypatch.setattr(
        api.cdek,
        '_get',
        AsyncMock(
            return_value=[
                point(location),
                point(dict(location, country_code='KZ')),
                point(dict(location, city_code=45)),
                dict(point(location), type='POSTAMAT'),
                dict(point(location), is_handout=False),
            ]
        ),
    )
    assert await api.cdek.points('RU', 44) == [{'id': 'X', 'name': 'Москва, Тест', 'hours': None}]


def test_migration_round_trip():
    from importlib import import_module

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module('migrations.alembic.versions.0137_router_orders')
    with sa.create_engine('sqlite://').begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            delivery = import_module('migrations.alembic.versions.0138_router_delivery')
            delivery.upgrade()
            for model in (RouterOrder, RouterStoryView):
                assert set(model.__table__.columns.keys()) == {
                    c['name'] for c in sa.inspect(conn).get_columns(model.__tablename__)
                }
            delivery.downgrade()
            migration.downgrade()
            assert not sa.inspect(conn).has_table('router_orders')
