"""Personal recap endpoints. All identifiers come from the authenticated session."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
from app.database.models import RecapView, User
from app.services.recap_2026 import END, START, YEAR, available, build_report


router = APIRouter(prefix='/events/ny-2027/recap', tags=['Cabinet recap'])
DB = Annotated[AsyncSession, Depends(get_cabinet_db)]
Viewer = Annotated[User, Depends(get_current_cabinet_user)]


def clock(response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    return datetime.now(UTC)


@router.get('/status')
async def status(response: Response, user: Viewer, db: DB):
    now = clock(response)
    enabled = available(user, now)
    view = await db.get(RecapView, (user.id, YEAR)) if enabled else None
    return {
        'available': enabled,
        'invite': enabled and view is None,
        'finished': bool(view and view.finished_at),
        'now': now,
        'start': START,
        'end': END,
    }


@router.get('')
async def recap(response: Response, user: Viewer, db: DB):
    now = clock(response)
    if not available(user, now):
        raise HTTPException(404)
    result = await build_report(db, user, now)
    if clock(response) >= END:
        raise HTTPException(404)
    return result or Response(status_code=204, headers={'Cache-Control': 'private, no-store'})


async def mark(db, uid, now, finished):
    insert = sqlite_insert if db.get_bind().dialect.name == 'sqlite' else pg_insert
    stmt = insert(RecapView).values(user_id=uid, year=YEAR, invited_at=now, finished_at=now if finished else None)
    result = await db.execute(stmt.on_conflict_do_nothing(index_elements=['user_id', 'year']))
    claimed = result.rowcount == 1
    if finished and not claimed:
        await db.execute(
            update(RecapView)
            .where(RecapView.user_id == uid, RecapView.year == YEAR, RecapView.finished_at.is_(None))
            .values(finished_at=now)
        )
    await db.commit()
    return claimed


@router.post('/invite')
async def invite(response: Response, user: Viewer, db: DB):
    now = clock(response)
    if not available(user, now):
        raise HTTPException(404)
    return {'show': await mark(db, user.id, now, False)}


@router.post('/finish')
async def finish(response: Response, user: Viewer, db: DB):
    now = clock(response)
    if not available(user, now):
        raise HTTPException(404)
    await mark(db, user.id, now, True)
    return {'finished': True}
