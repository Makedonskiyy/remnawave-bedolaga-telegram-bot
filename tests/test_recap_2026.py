import unittest
from datetime import UTC, date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cabinet.routes.recap_2026 import mark
from app.database.models import RecapView, SubscriptionEvent, Transaction
from app.services.recap_2026 import END, START, aggregate, available, payments_for, series_days


class RecapTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine('sqlite+aiosqlite://')
        async with self.engine.begin() as conn:
            for model in (RecapView, Transaction, SubscriptionEvent):
                await conn.run_sync(model.__table__.create)
        self.db = async_sessionmaker(self.engine, expire_on_commit=False)()

    async def asyncTearDown(self):
        await self.db.close()
        await self.engine.dispose()

    async def test_report_and_invitation_api(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
        from app.cabinet.routes import recap_2026
        from app.database.models import Subscription

        async with self.engine.begin() as conn:
            await conn.run_sync(Subscription.__table__.create)
        app = FastAPI()
        app.include_router(recap_2026.router)
        user = SimpleNamespace(id=1, created_at=START - timedelta(days=5))
        app.dependency_overrides[get_cabinet_db] = lambda: self.db
        app.dependency_overrides[get_current_cabinet_user] = lambda: user
        path = '/events/ny-2027/recap'
        with (
            patch.object(recap_2026, 'clock', return_value=START),
            patch('app.services.recap_2026.settings.RECAP_2026_ENABLED', True),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
                self.assertTrue((await client.get(path + '/status')).json()['invite'])
                self.assertTrue((await client.post(path + '/invite')).json()['show'])
                self.assertFalse((await client.post(path + '/invite')).json()['show'])
                report = await client.get(path + '?user_id=2')
                self.assertEqual(report.json()['tenureDays'], 6)
                self.assertIsNone(report.json()['traffic'])
                self.assertTrue((await client.post(path + '/finish')).json()['finished'])
                self.assertTrue((await client.get(path + '/status')).json()['finished'])
                user.id = 2
                self.assertTrue((await client.get(path + '/status')).json()['invite'])
                with patch.object(recap_2026, 'clock', return_value=END):
                    self.assertEqual((await client.get(path)).status_code, 404)
                    self.assertEqual((await client.post(path + '/invite')).status_code, 404)

    async def test_migration_preserves_ledger(self):
        import runpy
        from pathlib import Path

        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from sqlalchemy import text

        revision = runpy.run_path(str(Path(__file__).parents[1] / 'migrations/alembic/versions/0139_recap_views.py'))

        def exercise(conn):
            conn.execute(text('DROP TABLE recap_views'))
            conn.execute(text('DROP TABLE transactions'))
            conn.execute(text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
            conn.execute(text('CREATE TABLE transactions (id INTEGER PRIMARY KEY, amount_kopeks INTEGER)'))
            conn.execute(text('INSERT INTO transactions VALUES (1,-700)'))
            with Operations.context(MigrationContext.configure(conn)):
                revision['upgrade']()
                revision['upgrade']()
                self.assertEqual(
                    conn.execute(text('SELECT amount_kopeks,original_price_kopeks FROM transactions')).one(),
                    (-700, None),
                )
                revision['downgrade']()
                self.assertEqual(conn.scalar(text('SELECT amount_kopeks FROM transactions')), -700)

        async with self.engine.begin() as conn:
            await conn.run_sync(exercise)

    async def test_admin_playback(self):
        from uuid import uuid4

        from fastapi import Response
        from sqlalchemy import text

        from app.cabinet.routes.recap_analytics import Playback, analytics, record
        from app.database.models import RecapPlay

        async with self.engine.begin() as conn:
            await conn.run_sync(RecapPlay.__table__.create)
            await conn.execute(
                text(
                    'CREATE TABLE users (id INTEGER PRIMARY KEY, first_name TEXT, username TEXT, telegram_id INTEGER, status TEXT, created_at DATETIME)'
                )
            )
            await conn.execute(
                text("""INSERT INTO users VALUES
                (1,'One','alpha',1001,'active','2026-01-01'),
                (2,'Two','beta',1002,'active','2026-01-01'),
                (3,'Three','gamma',1003,'active','2026-01-01'),
                (4,'Four','delta',1004,'active','2027-01-03')""")
            )
        first = Playback(viewId=uuid4())
        await mark(self.db, 3, START, False)
        await record(self.db, 1, first, START)
        await record(self.db, 1, first, START)
        await record(self.db, 1, Playback(viewId=first.viewId, finished=True), START)
        await record(self.db, 1, Playback(viewId=first.viewId, finished=True), START)
        replay = Playback(viewId=uuid4(), finished=True)
        await record(self.db, 1, replay, START)
        await record(self.db, 1, Playback(viewId=replay.viewId), START)
        await record(self.db, 2, first, START)
        data = await analytics(Response(), self.db, 'all', '', 1)
        self.assertEqual(data['summary'], {'total': 3, 'views': 3, 'opened': 2, 'completed': 1})
        for status, uid in [('unseen', 3), ('started', 2), ('finished', 1)]:
            data = await analytics(Response(), self.db, status, '', 1)
            self.assertEqual([r['id'] for r in data['items']], [uid])
        data = await analytics(Response(), self.db, 'all', '@alpha', 1)
        self.assertEqual(data['items'][0]['finishes'], 2)
        self.assertEqual(data['summary']['total'], 1)

    async def test_january_replay(self):
        from app.database.models import Subscription
        from app.services.recap_2026 import YEAR_END, build_report

        async with self.engine.begin() as conn:
            await conn.run_sync(Subscription.__table__.create)
        user = SimpleNamespace(id=1, created_at=YEAR_END - timedelta(hours=1))
        self.assertEqual(END, YEAR_END + timedelta(days=1))
        self.assertTrue(available(user, END - timedelta(seconds=1)))
        self.assertFalse(available(SimpleNamespace(created_at=YEAR_END), YEAR_END))
        report = await build_report(self.db, user, END - timedelta(seconds=1))
        self.assertEqual(report['tenureDays'], 1)
        self.assertEqual(report['asOf'], YEAR_END.astimezone(UTC).isoformat())

    def test_schedule(self):
        user = SimpleNamespace(created_at=START)
        with patch('app.services.recap_2026.settings.RECAP_2026_ENABLED', True):
            self.assertTrue(available(user, START.astimezone(UTC)))
            self.assertTrue(available(user, END - timedelta(seconds=1)))
            self.assertFalse(available(user, END.astimezone(UTC)))
            self.assertFalse(available(user, START - timedelta(seconds=1)))

    async def test_unknown_purchase_does_not_create_partial_total(self):
        for description in ('Покупка тарифа VPN', 'unclassified'):
            self.db.add(
                Transaction(
                    user_id=1,
                    type='subscription_payment',
                    amount_kopeks=-500,
                    description=description,
                    completed_at=START,
                )
            )
        await self.db.commit()
        self.assertIsNone(await payments_for(self.db, 1, END))

    async def test_markers(self):
        self.assertTrue(await mark(self.db, 1, START, False))
        self.assertFalse(await mark(self.db, 1, START, False))
        self.assertFalse(await mark(self.db, 1, START, True))
        self.assertTrue(await mark(self.db, 2, START, True))
        self.assertFalse(await mark(self.db, 2, START, False))
        self.assertEqual(
            len((await self.db.scalars(select(RecapView).where(RecapView.finished_at.is_not(None)))).all()), 2
        )

    def test_traffic(self):
        a, b, c = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
        row = {'uuid': 'one', 'data': [0, 10, 20], 'total': 30}
        daily = series_days({'categories': [str(a), str(b), str(c)], 'series': [row, row]}, a, c)
        traffic, activity = aggregate(a, c, [(a, daily), (b, {b: 80, c: 10})])
        self.assertEqual(traffic['bytes'], 120)
        self.assertEqual(activity['activeDays'], 2)
        self.assertEqual(activity['eligibleDays'], 3)
        traffic, activity = aggregate(a, c, [(a, {a: 10, c: 20})])
        self.assertFalse(traffic['complete'])
        self.assertEqual(activity['activeDays'], 1)
        self.assertEqual(traffic['from'], str(c))
        self.assertEqual(traffic['bytes'], 20)

    async def test_partial_panel(self):
        from unittest.mock import AsyncMock

        from app.services.recap_2026 import read_profiles

        api = AsyncMock()
        start, end = date(2026, 1, 1), date(2026, 12, 31)
        api.get_bandwidth_stats_user.side_effect = [
            ValueError('range'),
            {'categories': ['2026-12-30', '2026-12-31'], 'series': [{'id': 9, 'data': ['123', 42.0]}]},
        ]
        traffic, activity, total = await read_profiles(api, [(None, start), (5, start)], start, end)
        self.assertEqual(traffic['bytes'], 165)
        self.assertEqual(traffic['peakDay'], '2026-12-30')
        self.assertFalse(traffic['complete'])
        self.assertTrue(traffic['partialProfiles'])
        self.assertEqual(activity['activeDays'], 2)
        self.assertIsNone(total)
        api.get_bandwidth_stats_user.side_effect = ValueError('missing stats')
        api.get_user_by_id.return_value = SimpleNamespace(lifetime_used_traffic_bytes=99999)
        self.assertEqual(await read_profiles(api, [(5, start)], start, end), (None, None, 99999))

    async def test_ledger(self):
        def payment(uid, paid, original, desc='Покупка тарифа VPN', kind='subscription_payment'):
            t = Transaction(
                user_id=uid,
                amount_kopeks=paid,
                original_price_kopeks=original,
                type=kind,
                description=desc,
                completed_at=START,
            )
            self.db.add(t)
            return t

        purchase = payment(1, -800, 1000)
        payment(1, -400, None, 'Дополнительный трафик')
        payment(1, -600, None).is_completed = False
        payment(1, 1500, None, kind='deposit')
        payment(2, -300, None)
        await self.db.commit()
        self.assertEqual(await payments_for(self.db, 1, END), {'spentKopeks': 800, 'savedKopeks': 200})
        self.assertIsNone((await payments_for(self.db, 2, END))['savedKopeks'])
        refund = payment(1, 200, None, kind='refund')
        await self.db.commit()
        self.assertIsNone(await payments_for(self.db, 1, END))
        self.db.add(
            SubscriptionEvent(
                event_type='refund', user_id=1, transaction_id=refund.id, extra={'original_transaction_id': purchase.id}
            )
        )
        await self.db.commit()
        self.assertEqual(await payments_for(self.db, 1, END), {'spentKopeks': 600, 'savedKopeks': None})
