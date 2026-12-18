"""Playback telemetry for the 2026 report. Never returns personal report contents."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user, require_permission
from app.database.models import RecapPlay, RecapView, User, UserStatus
from app.services.recap_2026 import YEAR, YEAR_END, available


router = APIRouter(tags=['Cabinet recap analytics'])
DB = Annotated[AsyncSession, Depends(get_cabinet_db)]
Viewer = Annotated[User, Depends(get_current_cabinet_user)]
can_view = require_permission('stats:read', 'users:read')


class Playback(BaseModel):
    viewId: UUID
    finished: bool = False


async def record(db, uid, body, now):
    insert = sqlite_insert if db.get_bind().dialect.name == 'sqlite' else pg_insert
    # Keep the season marker and the playback in one transaction. Finish may arrive first.
    marker = insert(RecapView).values(user_id=uid, year=YEAR, invited_at=now)
    await db.execute(marker.on_conflict_do_nothing(index_elements=['user_id', 'year']))
    play = insert(RecapPlay).values(user_id=uid, year=YEAR, view_id=str(body.viewId), started_at=now)
    await db.execute(play.on_conflict_do_nothing(index_elements=['user_id', 'year', 'view_id']))
    if body.finished:
        await db.execute(
            update(RecapPlay)
            .where(
                RecapPlay.user_id == uid,
                RecapPlay.year == YEAR,
                RecapPlay.view_id == str(body.viewId),
                RecapPlay.finished_at.is_(None),
            )
            .values(finished_at=now)
        )
        await db.execute(
            update(RecapView)
            .where(RecapView.user_id == uid, RecapView.year == YEAR, RecapView.finished_at.is_(None))
            .values(finished_at=now)
        )
    await db.commit()


@router.post('/events/ny-2027/recap/play')
async def play(body: Playback, user: Viewer, db: DB):
    now = datetime.now(UTC)
    if not available(user, now):
        raise HTTPException(404)
    await record(db, user.id, body, now)
    return {'ok': True}


@router.get('/admin/recap-2026', dependencies=[Depends(can_view)])
async def analytics(
    response: Response,
    db: DB,
    status: Literal['all', 'unseen', 'started', 'finished'] = 'all',
    search: str = Query('', max_length=80),
    page: int = Query(1, ge=1, le=1000000),
):
    response.headers['Cache-Control'] = 'private, no-store'
    p, v = RecapPlay, RecapView
    plays = (
        select(
            p.user_id,
            func.count().label('views'),
            func.count(p.finished_at).label('finishes'),
            func.max(p.started_at).label('last'),
        )
        .where(p.year == YEAR)
        .group_by(p.user_id)
        .subquery()
    )
    # Pre-0140 completions have one known finish, but no repeat history.
    legacy = case((v.finished_at.is_not(None), 1), else_=0)
    count = func.coalesce(plays.c.views, legacy)
    finishes = case((func.coalesce(plays.c.finishes, 0) > 0, plays.c.finishes), else_=legacy)
    query = (
        select(
            User.id,
            User.first_name,
            User.username,
            User.telegram_id,
            count.label('views'),
            finishes.label('finishes'),
            func.coalesce(plays.c.last, v.finished_at).label('last'),
        )
        .select_from(User)
        .outerjoin(plays, plays.c.user_id == User.id)
        .outerjoin(v, (v.user_id == User.id) & (v.year == YEAR))
        .where(User.status == UserStatus.ACTIVE.value, User.created_at < YEAR_END)
    )
    term = search.strip().lstrip('@')
    if term:
        filters = [
            func.lower(User.username).contains(term.lower(), autoescape=True),
            func.lower(User.first_name).contains(term.lower(), autoescape=True),
        ]
        if term.isascii() and term.isdigit() and int(term) < 2**63:
            filters.append(User.telegram_id == int(term))
            if int(term) < 2**31:
                filters.append(User.id == int(term))
        query = query.where(or_(*filters))
    users = query.subquery()
    completed = users.c.finishes > 0
    opened = users.c.views > 0
    totals = (
        (
            await db.execute(
                select(
                    func.count().label('total'),
                    func.count().filter(opened).label('opened'),
                    func.count().filter(completed).label('completed'),
                    func.coalesce(func.sum(users.c.views), 0).label('views'),
                ).select_from(users)
            )
        )
        .mappings()
        .one()
    )
    conditions = {'unseen': ~opened, 'started': opened & ~completed, 'finished': completed}
    listing = select(users)
    if status in conditions:
        listing = listing.where(conditions[status])
    size = 25
    rows = (
        (
            await db.execute(
                listing.order_by(users.c.last.desc().nulls_last(), users.c.id.desc())
                .offset((page - 1) * size)
                .limit(size)
            )
        )
        .mappings()
        .all()
    )
    return {'summary': dict(totals), 'items': [dict(row) for row in rows], 'pageSize': size}
