"""Synthetic demand before budget limits. Run python -m scripts.simulate_winter_2027."""

import csv
import sys
from bisect import bisect
from functools import lru_cache
from itertools import accumulate
from random import Random
from statistics import median

from app.services.winter_2027 import DEFAULT, STAGES, odds


@lru_cache(maxsize=50000)
def distribution(last, commons, legends, mythics, minutes, holiday):
    # Sufficient statistics for the live odds function, without retaining full histories.
    draws = [dict(title='', tier=i, random=True) for i in [3] * legends + [4] * mythics + [1] + [0] * commons]
    draws[-1].update(title=last, minutes=minutes)
    rows = odds(draws[::-1], DEFAULT['weights'], 10**9, holiday)
    if len(rows) < 2:
        raise ValueError('Insufficient prize pool')
    return rows, list(accumulate(p['percent'] for p in rows))


# visits, initial points/flakes from additional tasks, referral VPN days, restored dates, boxes
profiles = {
    'rare': (3, 0, 0, 0, 0, 0),
    'regular': (9, 5, 80, 0, 0, 0),
    'full': (15, 5, 80, 0, 0, 0),
    'friends': (10, 100, 3130, 54, 0, 3),
    'purchase': (10, 50, 1180, 0, 0, 3),
    'max': (10, 100, 5730, 114, 5, 3),
}


def member(rng, params):
    visits, extra, flakes, vpn, restores, boxes = params
    days = sorted(rng.sample(range(15), visits)) if not restores else list(range(5, 15)) + list(range(5))
    progress = min(100, 2 + visits + 5 * len(days) + 2 * (visits >= 5) + 3 * (visits >= 10) + extra)
    flakes += 50 + 5 * visits + 30 * (visits >= 5) + 50 * (visits >= 10) - 75 * restores - 150 * boxes
    bonus = 0
    for level, (kind, n) in STAGES.items():
        if progress >= level:
            if kind == 'flakes':
                flakes += n
            elif kind == 'bonus':
                bonus += n
            else:
                vpn += n // 1440
    last = ''
    commons = legends = mythics = minutes = mask = codes = 0
    for day in days + [-1] * boxes:
        if day >= 0:
            flakes += rng.randint(15, 35) + 100 * (day == 10)
        holiday = 9 if day in (9, 10) else 3 if day in (3, 14) else -1
        rows, cdf = distribution(last, commons, legends, mythics, minutes, holiday)
        p = rows[bisect(cdf, rng.random() * cdf[-1])]
        i = p['tier']
        mask |= 1 << i
        last = p['title']
        commons = commons + 1 if not i else 0
        legends += i == 3
        mythics += i == 4
        if p['kind'] == 'vpn':
            minutes += p['amount']
        elif p['kind'] == 'bonus':
            bonus += p['amount']
        elif p['kind'] == 'code':
            codes += 1
        else:
            flakes += p['amount']
    if boxes:
        buy = min(2, flakes // 300)
        bonus += 50 * buy
        flakes -= 300 * buy
        for price, n, limit in [(1800, 30, 1), (500, 7, 2), (250, 3, 3), (100, 1, 5)]:
            buy = min(limit, flakes // price)
            vpn += buy * n
            flakes -= buy * price
    return bonus, vpn + minutes / 1440, mask, progress == 100, codes


def main():
    out = csv.writer(sys.stdout, lineterminator='\n')
    out.writerow(
        [
            'profile',
            'participants',
            'seed',
            'rub_total',
            'rub_mean',
            'median',
            'p95',
            'p99',
            'max',
            'vpn_days',
            'full',
            'codes',
            'common',
            'rare',
            'epic',
            'legend',
            'myth',
        ]
    )
    for name, params in profiles.items():
        for seed in [2026, 2027]:
            rng = Random(seed)
            values = []
            vpn = full = codes = 0
            tiers = [0] * 5
            for n in range(1, 50001):
                b, v, mask, f, c = member(rng, params)
                values.append(b)
                vpn += v
                full += f
                codes += c
                for i in range(5):
                    tiers[i] += bool(mask & (1 << i))
                if n in (1000, 10000, 50000):
                    a = sorted(values)
                    out.writerow(
                        [
                            name,
                            n,
                            seed,
                            sum(a),
                            round(sum(a) / n, 2),
                            median(a),
                            a[n * 95 // 100 - 1],
                            a[n * 99 // 100 - 1],
                            a[-1],
                            round(vpn, 2),
                            full,
                            codes,
                            *tiers,
                        ]
                    )


if __name__ == '__main__':
    main()
