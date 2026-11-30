"""Deterministic, fictional NIFTY option sessions for offline replay."""

from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
import gzip
import hashlib
import json
from math import erf, exp, log, pi, sin, sqrt
from pathlib import Path
import random

from .execution import IST, tick_price

SOURCE = 'SYNTHETIC_VARIED_120_V1; not historical or executable evidence'
CASES = ("uptrend", "downtrend", "normal", "wide_range", "narrow_chop", "squeeze_up", "squeeze_down",
         "false_breakout", "flash_crash", "v_reversal", "iv_crush", "theta_decay", "wide_spread",
         "liquidity_disappears", "stale_feed", "event_shock", "gap_reversal", "partial_depth",
         "missing_greeks", "market_halt", "expiry_day", "random")


def option_value(spot, strike, years, iv, call):
    sigma, rate = iv/100, .06
    years = max(years, 1/(365*24*60))
    root = sqrt(years)
    d1 = (log(spot/strike)+(rate+sigma*sigma/2)*years)/(sigma*root)
    d2 = d1-sigma*root
    cdf = lambda z: (1+erf(z/sqrt(2)))/2
    density = exp(-d1*d1/2)/sqrt(2*pi)
    discount = exp(-rate*years)
    price = spot*cdf(d1)-strike*discount*cdf(d2) if call else strike*discount*cdf(-d2)-spot*cdf(-d1)
    theta = (-spot*density*sigma/(2*root) + (-rate*strike*discount*cdf(d2) if call else rate*strike*discount*cdf(-d2)))/365
    return dict(price=max(0, price), delta=cdf(d1) if call else cdf(d1)-1,
                gamma=density/(spot*sigma*root), vega=spot*density*root/100, theta=theta, iv=iv)


def frame(now, prices, *, options, vix, source, executed_order_flow):
    start = now - timedelta(minutes=len(prices))
    bars = []
    for i, close in enumerate(prices):
        opened = prices[i - 1] if i else close - 10
        bars.append(dict(time=(start + timedelta(minutes=i)).isoformat(), open=opened,
                         high=max(opened, close) + 1, low=min(opened, close) - 1,
                         close=close, volume=0))
    return dict(timestamp=now.isoformat(), context_time=now.isoformat(), market_open=True,
                vix=vix, bars=bars, options=options, source=source,
                executed_order_flow=executed_order_flow)


def session(name, seed, session_date):
    rng = random.Random(seed)
    start = datetime.combine(session_date, time(9, 15), tzinfo=IST)
    days_to_thursday = (3 - session_date.weekday()) % 7
    if name != 'expiry_day' and days_to_thursday == 0:
        days_to_thursday = 7
    if name == 'expiry_day':
        days_to_thursday = 0
    expiry = start.replace(hour=15, minute=30) + timedelta(days=days_to_thursday)
    initial = rng.uniform(23500, 26500)
    spot, previous, prices = initial, initial, []
    rounded = int(round(initial / 100) * 100)
    contracts = [(strike, kind) for strike in range(rounded-400, rounded+401, 100) for kind in ('CE', 'PE')]
    volume, oi = {c: rng.randrange(3000, 8000) for c in contracts}, {c: rng.randrange(30000, 150001) for c in contracts}
    prev_oi = dict(oi)
    noise = rng.uniform(4, 12)
    drift = rng.uniform(1.4, 3.8)
    base_iv = rng.uniform(13, 25)
    shock_at = rng.randint(45, 230)
    reversal_at = shock_at + rng.choice((3, 4, 5))
    shock_duration = rng.randint(15, 75)
    shock_size = rng.uniform(110, 320)
    shock_sign = rng.choice((-1, 1))
    pivot = rng.randint(85, 245)
    phase = rng.uniform(0, 2 * pi)
    period = rng.uniform(40, 100)
    opening_sign = rng.choice((-1, 1))
    if name == 'gap_reversal':
        spot += opening_sign * rng.uniform(70, 180)
        previous = spot
    iv_before = rng.uniform(18, 32)
    iv_after = rng.uniform(8, 15)
    random_drift = rng.uniform(-2.2, 2.2)
    for minute in range(361):
        now = start + timedelta(minutes=minute+1)
        iv = base_iv
        if name in ('wide_range', 'narrow_chop', 'theta_decay'):
            amplitude = 90 if name == 'wide_range' else 5 if name == 'narrow_chop' else 3
            jitter = 1 if name == 'wide_range' else .3 if name == 'narrow_chop' else 0
            spot = initial + amplitude * sin(minute * 2 * pi / period + phase) + rng.gauss(0, jitter)
        elif name in ('squeeze_up', 'squeeze_down'):
            direction = 1 if name == 'squeeze_up' else -1
            step = rng.gauss(0, noise * .15) if minute < shock_at else direction * drift * 1.5 + rng.gauss(0, noise * .45)
            if minute == shock_at:
                step += direction * rng.uniform(25, 65)
            spot += step
        else:
            direction = 1 if name == 'uptrend' else -1 if name == 'downtrend' else 0
            if name == 'v_reversal':
                direction = opening_sign if minute < pivot else -opening_sign
            elif name == 'gap_reversal':
                direction = opening_sign if minute < shock_at else -opening_sign
            elif name == 'random':
                direction = random_drift / drift
                if minute >= pivot:
                    direction *= -0.7
            elif name == 'normal':
                direction = .25
            spot += direction * drift + rng.gauss(0, noise)
        if name in ('false_breakout', 'flash_crash', 'event_shock') and minute == shock_at:
            spot += shock_sign * (shock_size if name != 'false_breakout' else shock_size * .45)
        if name == 'false_breakout' and minute == reversal_at:
            spot -= shock_sign * shock_size * .55
        if name == 'event_shock' and shock_at <= minute < shock_at + shock_duration:
            iv = min(60, base_iv + rng.uniform(8, 20))
        if name == 'iv_crush':
            iv = iv_before if minute < shock_at else iv_after
        prices.append(spot)
        snap = frame(now, prices[-60:], options=[], vix=iv, source=SOURCE, executed_order_flow=None)
        for strike, kind in contracts:
            contract = (strike, kind)
            model = option_value(spot, strike, (expiry-now).total_seconds()/(365*86400), iv, kind == 'CE')
            ltp = model.pop('price')
            spread = max(.10, ltp * (rng.uniform(.04, .07) if name == 'wide_spread' else rng.uniform(.001, .006)))
            bid = tick_price(max(.05, ltp-spread/2), .05, False)
            ask = tick_price(max(bid+.05, ltp+spread/2), .05, True)
            direction = 1 if kind == 'CE' else -1
            participation = max(0, direction * (spot-previous))
            volume[contract] += int(65*(2+participation))
            oi[contract] += 65 if participation > 2 else 0
            bid_qty, ask_qty = ((1950, 1300) if participation > 2 else (1300, 1300))
            disrupted = shock_at <= minute < min(355, shock_at + shock_duration)
            if name == 'liquidity_disappears' and disrupted:
                bid_qty = 0
            if name == 'partial_depth' and disrupted:
                bid_qty = 10
            quote_time = now - timedelta(minutes=5) if name == 'stale_feed' and disrupted else now
            q = dict(key=f'NSE_FO|SYN-{strike}-{kind}', kind=kind, expiry=expiry.date().isoformat(),
                strike=strike, lot=65, freeze=1800, tick=.05, bid=bid, ask=ask,
                bid_qty=bid_qty, ask_qty=ask_qty, quote_time=quote_time.isoformat(),
                greeks_time=now.isoformat(), greeks_timestamp_basis='synthetic model', volume=volume[contract],
                oi=oi[contract], prev_oi=prev_oi[contract], ltp=ltp, last_trade_time=int(quote_time.timestamp()*1000),
                total_buy_quantity=bid_qty*10, total_sell_quantity=ask_qty*10,
                lower_circuit=.05, upper_circuit=max(1000, ask*3), **model,
                depth={'buy': [dict(price=max(.05, bid-i*.05), quantity=bid_qty, orders=10+i) for i in range(5)],
                       'sell': [dict(price=ask+i*.05, quantity=ask_qty, orders=12+i) for i in range(5)]})
            if name == 'missing_greeks':
                q.pop('delta')
            snap['options'].append(q)
        if name == 'market_halt' and shock_at <= minute < shock_at + shock_duration:
            snap['market_open'] = False
        previous = spot
        yield snap


def generate(output: Path, names: Sequence[str], *, seed: int, first_date: date) -> int:
    """Write a fresh manifest and one hashed gzip tape per requested scenario occurrence.

    Preserve roster order and advance fictional dates across weekdays. Repeated
    scenarios receive successive seeds. The manifest is written after all tapes.
    """
    if isinstance(names, str):
        raise ValueError('Provide a sequence of scenario names')
    if not names:
        raise ValueError('At least one scenario is required')
    if any(name not in CASES for name in names):
        raise ValueError(f'Unknown scenario. Supported names: {", ".join(CASES)}')
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError('The first seed must be a nonnegative integer')
    if not isinstance(first_date, date) or isinstance(first_date, datetime):
        raise ValueError('The first fictional session must be a calendar date')

    plan = []
    current = first_date
    for index, name in enumerate(names):
        # Non-expiry sessions can use a contract expiring up to seven days later.
        while current <= date.max - timedelta(days=7) and current.weekday() >= 5:
            current += timedelta(days=1)
        if current > date.max - timedelta(days=7):
            raise ValueError('The scenario roster exceeds the supported calendar range')
        plan.append((name, seed + index, current))
        current += timedelta(days=1)

    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    manifest = []
    for name, case_seed, session_date in plan:
        digest = hashlib.sha256()
        count = 0
        tape = output / f'{name}-{case_seed}.jsonl.gz'
        with tape.open('xb') as raw, gzip.GzipFile(
                fileobj=raw, filename='', mode='wb', compresslevel=5, mtime=0) as stream:
            for snapshot in session(name, case_seed, session_date):
                line = (json.dumps(snapshot, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
                stream.write(line)
                digest.update(line)
                count += 1
        manifest.append(dict(scenario=name, seed=case_seed, fictional_date=session_date.isoformat(),
                             snapshots=count, sha256=digest.hexdigest()))
    (output / 'days.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return len(manifest)
