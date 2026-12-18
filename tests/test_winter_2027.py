import runpy
import unittest
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.models import RecapPlay, RecapView, RouterOrder, Subscription, SubscriptionEvent, Transaction, User
from app.services import winter_2027 as w


class WinterTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine('sqlite+aiosqlite://')
        async with self.engine.begin() as conn:
            await conn.run_sync(w.Base.metadata.tables['dedicated_server_orders'].create)
            for model in (User, Subscription, Transaction, SubscriptionEvent, RouterOrder, RecapPlay, RecapView):
                await conn.run_sync(model.__table__.create)
            for table in w.Base.metadata.tables.values():
                if table.name.startswith('winter_2027_'):
                    await conn.run_sync(table.create)
        self.db = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.user = User(id=1, telegram_id=None, created_at=w.START)
        self.db.add(self.user)
        await self.db.commit()
        self.now = w.START
        await self.action('admin/config', {'config': w.DEFAULT | dict(enabled=True, budget=1000)}, admin=True)

    async def asyncTearDown(self):
        await self.db.close()
        await self.engine.dispose()

    async def action(self, path, body=None, key=None, admin=False):
        g = w.Game(self.db, self.user, self.now)
        g.admin = admin
        try:
            result = await g.execute(path, body or {}, key or str(uuid4()))
            state = await g.state()
            await self.db.commit()
            return state | result
        except Exception:
            await self.db.rollback()
            await self.db.refresh(self.user)
            raise

    def test_default_autostart(self):
        self.assertEqual(w.DEFAULT['budget'], 3_000_000)
        start = w.datetime(2026, 12, 22, tzinfo=w.MSK)
        end = w.datetime(2027, 1, 6, tzinfo=w.MSK)
        self.assertFalse(w.active(w.DEFAULT, start - timedelta(seconds=1)))
        self.assertTrue(w.active(w.DEFAULT, start))
        self.assertTrue(w.active(w.DEFAULT, end - timedelta(seconds=1)))
        self.assertFalse(w.active(w.DEFAULT, end))

    async def test_daily(self):
        s = await self.action('start')
        self.assertEqual((s['points'], s['flakes']), (3, 55))
        self.assertEqual((await self.action('visit'))['flakes'], 55)
        path = 'calendar/' + w.DATES[0] + '/open'
        data = dict(odds=s['tokens'][w.DATES[0]])
        a = await self.action(path, data, 'same')
        b = await self.action(path, data, 'same')
        self.assertEqual(a['result'], b['result'])
        with self.assertRaises(HTTPException):
            await self.action(path, data)
        with self.assertRaises(HTTPException):
            await self.action('admin/stop')
        with self.assertRaises(HTTPException):
            await self.action('visit', key='same')
        self.now = w.END
        with self.assertRaises(HTTPException):
            await self.action('visit')
        self.assertFalse((await w.Game(self.db, self.user, self.now).state())['active'])

    async def test_full_calendar(self):
        s = await self.action('start')
        for k in ('faq', 'guide', 'channel'):
            await self.action(f'tasks/{k}/verify')
        for day, d in enumerate(w.DATES):
            self.now = w.START + timedelta(days=day)
            s = await self.action('visit')
            s = await self.action(f'calendar/{d}/open', dict(odds=s['tokens'][d]))
            if day in (9, 10):
                self.assertGreaterEqual(s['result']['tier'], 2)
            if day in (3, 14):
                self.assertGreaterEqual(s['result']['tier'], 1)
        self.assertEqual(s['points'], 100)
        self.assertEqual(len(s['opened']), 15)
        self.assertEqual(await self.db.scalar(sa.select(w.budget.c.reserved)), 0)
        self.assertEqual(s['flakes'], await self.db.scalar(sa.select(sa.func.sum(w.ledger.c.flakes))))
        self.assertLessEqual(sum(p.get('minutes', 0) for p in s['history'] if p.get('random')), 86400)

    async def test_apply(self):
        await self.action('start')
        g = w.Game(self.db, self.user, self.now)
        await g.load(True)
        p = await g.grant('test', 'vpn', 180)
        old = self.now.astimezone(w.UTC) + timedelta(days=4)
        sub = Subscription(id=1, user_id=1, status='active', is_trial=False, end_date=old, start_date=self.now)
        self.db.add(sub)
        await self.db.commit()
        path = 'rewards/' + p['id'] + '/apply'
        with self.assertRaises(HTTPException):
            await self.action(path, dict(subscriptionId=2))
        await self.action(path, dict(subscriptionId=1), 'apply')
        await self.action(path, dict(subscriptionId=1), 'apply')
        self.assertEqual((await self.db.get(Subscription, 1)).end_date, old + timedelta(minutes=180))
        from app.services.winter_worker import deliver

        await deliver(self.db, self.now.astimezone(w.UTC))
        self.assertEqual(await self.db.scalar(sa.select(w.outbox.c.attempts)), 1)

    async def test_cabinet(self):
        from unittest.mock import patch

        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
        from app.cabinet.routes import recap_2026, winter_2027 as api

        app = FastAPI()
        app.include_router(api.router)
        app.include_router(recap_2026.router)
        app.dependency_overrides[get_cabinet_db] = lambda: self.db
        app.dependency_overrides[get_current_cabinet_user] = lambda: self.user
        app.dependency_overrides[api.access[0].dependency] = lambda: self.user
        with patch.object(api, 'clock', return_value=w.START), patch.object(recap_2026, 'clock', return_value=w.START):
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
                self.assertTrue((await client.get(api.ROOT + '/recap/status')).json()['available'])
                key = str(uuid4())
                headers = {'Idempotency-Key': key}
                res = await client.post(api.ROOT + '/start', json={}, headers=headers)
                self.assertEqual(res.status_code, 200, res.text)
                self.assertTrue(res.json()['started'])
                for path in ('/state', '/rewards', '/shop', '/tasks', '/prizes', '/operations/' + key):
                    self.assertEqual((await client.get(api.ROOT + path)).status_code, 200, path)
                for path in ('/summary', '/participants', '/participants/1', '/rewards', '/sync'):
                    self.assertEqual((await client.get(api.ADMIN + path)).status_code, 200, path)
                denied = await client.post(api.ROOT + '/admin/stop', json={}, headers={'Idempotency-Key': str(uuid4())})
                self.assertEqual(denied.status_code, 403)
                await self.db.refresh(self.user)
                self.assertEqual((await client.get(api.ROOT + '/operations/' + str(uuid4()))).status_code, 404)

    async def test_budget(self):
        await self.action('admin/config', {'config': w.DEFAULT | dict(version=1, enabled=True, budget=50)}, admin=True)
        s = await self.action('start')
        self.assertFalse(any(x['kind'] == 'bonus' for x in s['chances']))
        second = User(id=2, created_at=w.START)
        self.db.add(second)
        await self.db.commit()
        with self.assertRaises(HTTPException):
            await w.Game(self.db, second, w.START).execute('start', {}, 'second')
        await self.db.rollback()

    async def test_refund(self):
        t = w.TransactionType
        when = w.START.astimezone(w.UTC)
        self.db.add(
            Transaction(
                id=1,
                user_id=1,
                type=t.SUBSCRIPTION_PAYMENT.value,
                amount_kopeks=-20000,
                is_completed=True,
                completed_at=when,
                description='Продление подписки на 90 дней',
            )
        )
        await self.db.commit()
        s = await self.action('start')
        self.assertEqual(s['flakes'], 285)  # includes the 10% milestone
        self.db.add(
            Transaction(id=2, user_id=1, type=t.REFUND.value, amount_kopeks=20000, is_completed=True, completed_at=when)
        )
        self.db.add(
            SubscriptionEvent(user_id=1, transaction_id=2, event_type='refund', extra={'original_transaction_id': 1})
        )
        await self.db.commit()
        for _ in range(2):
            self.assertEqual((await self.action('visit'))['flakes'], 55)

    async def test_checkout(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from app.services import winter_checkout as c
        from app.services.pricing_engine import RenewalPricing

        await self.action('start')
        g = w.Game(self.db, self.user, self.now)
        await g.load(True)
        p = await g.grant('test', 'code', 35)
        await self.db.commit()
        self.user.balance_kopeks = 50000
        price = RenewalPricing(10000, 0, 0, 0, 0, 0, 10000, 30, True)
        self.assertEqual(c.amounts(price, 4000, 0)['amount'], 7000)
        sub = SimpleNamespace(id=1, end_date=w.END)
        req = c.Selection(subscriptionId=1, days=30, reward=p['id'])
        with (
            patch.object(c, 'price', AsyncMock(return_value=(self.user, sub, price))),
            patch.object(c.SubscriptionRenewalService, 'finalize', new_callable=AsyncMock) as pay,
        ):
            offer = await c.checkout(self.db, self.user, req, self.now)
            self.assertEqual(offer['amount'], 6500)
            req = c.Confirmation(**req.model_dump(), token=offer['token'])
            key = str(uuid4())
            pay.side_effect = c.SubscriptionRenewalChargeError('failed')
            self.assertEqual((await c.checkout(self.db, self.user, req, self.now, key))['state'], 'cancelled')
            pay.side_effect = None
            pay.return_value = SimpleNamespace(transaction=SimpleNamespace(id=4))
            key = str(uuid4())
            for _ in range(2):
                self.assertEqual((await c.checkout(self.db, self.user, req, self.now, key))['state'], 'paid')
            self.assertEqual(pay.await_count, 2)
            with self.assertRaises(HTTPException):
                await c.checkout(self.db, self.user, req, self.now, str(uuid4()))

    async def test_shop_restore_and_guarantee(self):
        self.now = w.START + timedelta(days=4)
        await self.action('start')
        await self.action('tasks/faq/verify')
        s = await self.action('tasks/guide/verify')
        path = 'calendar/' + w.DATES[3] + '/restore'
        with self.assertRaises(HTTPException):
            await self.action(path, {'odds': 'old'})
        s = await self.action(path, {'odds': s['tokens'][w.DATES[3]]})
        self.assertEqual(s['restored'], [3])
        self.assertGreaterEqual(s['result']['tier'], 1)
        self.assertEqual(s['shop'][0]['left'], 4)
        with self.assertRaises(HTTPException):
            await self.action('shop/one/buy', {'cost': 0})
        with self.assertRaises(HTTPException):
            await self.action('shop/month/buy', {'cost': 1800})
        self.assertTrue(
            all(
                x['tier'] >= 1
                for x in w.odds([dict(random=True, title='3 часа VPN', tier=0)] * 3, w.DEFAULT['weights'], 0, -1)
            )
        )

    async def test_two_tabs(self):
        import asyncio
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            engine = create_async_engine('sqlite+aiosqlite:///' + (Path(folder) / 'game.db').as_posix())
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            try:
                async with engine.begin() as conn:
                    for m in (User, Transaction, SubscriptionEvent, RouterOrder):
                        await conn.run_sync(m.__table__.create)
                    for t in w.Base.metadata.tables.values():
                        if t.name.startswith('winter_2027_'):
                            await conn.run_sync(t.create)
                async with sessions.begin() as db:
                    db.add(User(id=1, created_at=w.START))
                    await db.execute(
                        w.rules.insert().values(
                            version=1,
                            author=1,
                            config=w.DEFAULT | dict(enabled=True, budget=50, version=1),
                            created_at=w.START,
                        )
                    )
                    await db.flush()
                    await w.Game(db, self.user, w.START).execute('start', {}, 'start')

                async def tab():
                    async with sessions.begin() as db:
                        g = w.Game(db, self.user, w.START)
                        token = w.digest(w.odds([], w.DEFAULT['weights'], 0, 0))
                        await g.execute('calendar/' + w.DATES[0] + '/open', dict(odds=token), str(uuid4()))

                results = await asyncio.gather(tab(), tab(), return_exceptions=True)
                self.assertEqual(results.count(None), 1, results)
                self.assertEqual(sum(isinstance(r, HTTPException) for r in results), 1, results)
                async with sessions() as db:
                    self.assertEqual(await db.scalar(sa.select(sa.func.count()).select_from(w.rewards)), 1)
            finally:
                await engine.dispose()

    async def test_postgres_schema(self):
        from sqlalchemy.dialects import postgresql

        dialect = postgresql.dialect()
        ddl = []

        def compile_sql(stmt, *a, **kw):
            ddl.append(str(stmt.compile(dialect=dialect)))

        engine = sa.create_mock_engine('postgresql://', compile_sql)
        w.Base.metadata.create_all(engine)
        self.assertEqual(sum('CREATE TABLE winter_2027_' in sql for sql in ddl), 9)
        self.assertTrue(any('CREATE TABLE recap_plays' in sql for sql in ddl))

    async def test_admin_draft_and_clock(self):
        cfg = w.DEFAULT | dict(enabled=False, version=1, budget=300)
        state = await self.action('admin/draft', {'config': cfg}, admin=True)
        self.assertTrue(state['active'])
        self.assertEqual(state['admin']['draft']['budget'], 300)
        self.assertEqual(state['admin']['budget'], 1000)
        self.now = w.START + timedelta(days=10)
        state = await self.action('start')
        self.assertTrue(state['active'])
        from app.services.recap_2026 import available

        self.assertTrue(available(self.user, self.now))
        self.assertFalse(available(self.user, self.now + timedelta(days=1)))
        self.now = w.CLAIM
        state = await w.Game(self.db, self.user, self.now).state()
        self.assertFalse(state['active'] or state['hat'])
        self.assertTrue(state['snow'])
        self.assertFalse((await w.Game(self.db, self.user, w.datetime(2027, 3, 1, tzinfo=w.MSK)).state())['snow'])

    async def test_repeat_after_recovery(self):
        from unittest.mock import AsyncMock, patch

        from app.services.winter_worker import deliver

        await self.action('start')
        g = w.Game(self.db, self.user, self.now)
        await g.load(True)
        p = await g.grant('test', 'vpn', 360)
        old = self.now.astimezone(w.UTC) + timedelta(days=4)
        sub = Subscription(
            id=1, user_id=1, status='active', is_trial=False, end_date=old, start_date=self.now, remnawave_id=42
        )
        self.db.add(sub)
        await self.db.commit()
        await self.action('rewards/' + p['id'] + '/apply', dict(subscriptionId=1))
        with patch('app.services.remnawave_service.RemnaWaveService') as service:
            api = service.return_value.get_api_client.return_value.__aenter__.return_value
            api.update_user = AsyncMock(side_effect=[TimeoutError(), True])
            now = self.now.astimezone(w.UTC)
            await deliver(self.db, now)
            sub.end_date += timedelta(days=1)
            await self.db.commit()
            await deliver(self.db, now + timedelta(minutes=1))
            self.assertEqual(api.update_user.await_count, 2)
            api.update_user.assert_awaited_with(42, expire_at=old + timedelta(days=1, hours=6))
            self.assertFalse(await deliver(self.db, now + timedelta(minutes=2)))
            from app.services.winter_worker import notify

            bot = AsyncMock()
            self.user.telegram_id = 1234
            await self.db.flush()
            self.assertTrue(await notify(self.db, now + timedelta(minutes=3), bot))
            self.assertFalse(await notify(self.db, now + timedelta(minutes=4), bot))
            bot.send_message.assert_awaited_once()

    async def test_revisions(self):
        root = Path(__file__).parents[1] / 'migrations/alembic/versions'
        revisions = [runpy.run_path(str(next(root.glob(f'{v:04}_*.py')))) for v in (139, 140, 141)]

        def exercise(conn):
            conn.execute(sa.text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
            conn.execute(sa.text('CREATE TABLE transactions (id INTEGER PRIMARY KEY)'))
            conn.execute(sa.text('INSERT INTO transactions VALUES (42)'))
            with Operations.context(MigrationContext.configure(conn)):
                for rev in revisions:
                    rev['upgrade']()
                    rev['upgrade']()
                self.assertIn('winter_2027_rewards', sa.inspect(conn).get_table_names())
                for rev in reversed(revisions):
                    rev['downgrade']()
                self.assertEqual(conn.scalar(sa.text('SELECT id FROM transactions')), 42)
                for rev in revisions:
                    rev['upgrade']()

        engine = create_async_engine('sqlite+aiosqlite://')
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
        await engine.dispose()
