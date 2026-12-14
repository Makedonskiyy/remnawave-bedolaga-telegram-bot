"""Only the server talks to CDEK. Never trust a client-supplied pickup address."""

import asyncio
import time
from decimal import ROUND_CEILING, Decimal
from typing import Literal

import httpx
from fastapi import HTTPException

from app.config import settings


Country = Literal['RU', 'KZ', 'KG', 'AM', 'BY']
_lock = asyncio.Lock()
_token = ''
_expires = 0.0


async def _get(path, *, body=None, **params):
    global _token, _expires
    if not settings.CDEK_CLIENT_ID or not settings.CDEK_CLIENT_SECRET:
        raise HTTPException(503, 'Выбор ПВЗ пока недоступен')
    try:
        async with httpx.AsyncClient(base_url='https://api.cdek.ru/v2/', timeout=10) as client:
            async with _lock:
                if time.monotonic() >= _expires:
                    res = await client.post(
                        'oauth/token',
                        data={
                            'grant_type': 'client_credentials',
                            'client_id': settings.CDEK_CLIENT_ID,
                            'client_secret': settings.CDEK_CLIENT_SECRET,
                        },
                    )
                    auth = res.raise_for_status().json()
                    _token = auth['access_token']
                    _expires = time.monotonic() + int(auth['expires_in']) - 60
            headers = {'Authorization': f'Bearer {_token}'}
            if body is None:
                res = await client.get(path, params=params, headers=headers)
            else:
                res = await client.post(path, json=body, headers=headers)
            if res.status_code == 401:
                _expires = 0
            rows = res.raise_for_status().json()
            if isinstance(rows, dict if body is not None else list):
                return rows
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        pass
    raise HTTPException(503, 'СДЭК временно недоступен. Повторите поиск позже.')


async def cities(country: Country, q: str):
    rows = await _get('location/cities', country_codes=country, city=q.strip(), size=50)
    return [
        {'id': r['code'], 'name': ', '.join(filter(None, [r['city'], r.get('region')]))}
        for r in rows
        if r.get('country_code') == country and r.get('code') and r.get('city')
    ]


async def points(country: Country, city: int):
    rows = await _get('deliverypoints', country_code=country, city_code=city, type='PVZ', is_handout='true')
    result = []
    for row in rows:
        loc = row.get('location') or {}
        if (
            row.get('type') != 'PVZ'
            or loc.get('country_code') != country
            or loc.get('city_code') != city
            or not row.get('code')
            or not loc.get('address')
            or not loc.get('city')
            or row.get('is_handout') is False
        ):
            continue
        point = {'id': row['code'], 'name': f'{loc["city"]}, {loc["address"]}', 'hours': row.get('work_time')}
        lat, lon = loc.get('latitude'), loc.get('longitude')
        if isinstance(lat, (float, int)) and isinstance(lon, (float, int)) and -85 <= lat <= 85 and -180 <= lon <= 180:
            point.update(lat=lat, lon=lon)
        result.append(point)
    return sorted(result, key=lambda p: p['name'])


async def delivery_rub(country: Country, city: int, sku: str) -> int:
    if country == 'RU':
        return 0
    package = {'weight': settings.CDEK_ROUTER_WEIGHT}
    box = settings.CDEK_ROUTER_BOXES.get(sku)
    if box is not None:
        if len(box) != 3 or min(box) <= 0:
            raise HTTPException(503, 'Проверьте размеры упаковки СДЭК')
        package.update(zip(('length', 'width', 'height'), box, strict=True))
    response = await _get(
        'calculator/tariff',
        body={
            'type': 1,
            'tariff_code': settings.CDEK_ROUTER_TARIFF,
            'currency': 1,
            'from_location': {'code': settings.CDEK_ROUTER_ORIGIN},
            'to_location': {'code': city},
            'packages': [package],
        },
    )
    try:
        price = Decimal(str(response.get('total_sum')))
        if (
            not response.get('errors')
            and response.get('currency') in ('RUB', 1, '1')
            and price.is_finite()
            and 0 < price <= 1000000
        ):
            return int(price.to_integral_value(rounding=ROUND_CEILING))
    except ArithmeticError:
        pass
    raise HTTPException(
        503, 'Не удалось рассчитать стоимость СДЭК в рублях. Выберите другой город или обратитесь в поддержку.'
    )
