"""Chronological, wallet-carrying replay of three Shock strategies."""
from collections import Counter, defaultdict
import csv
from datetime import date, datetime
import gzip
import hashlib
import json
from math import isfinite
from pathlib import Path

from .adaptive import ShockAdaptivePlus, ShockAdaptiveTrendLock
from .credit import CreditOverlay
from .execution import LOT, ROUND_TRIP_FEE, PaperAccount
from .focused import ShockAdaptiveFocused
from .synthetic import CASES, SOURCE


BOTS = ('adaptive', 'adaptive_lock', 'adaptive_focused')


def strategy(name, core):
    if name == 'adaptive':
        return ShockAdaptivePlus(core)
    if name == 'adaptive_lock':
        return ShockAdaptiveTrendLock(core)
    if name == 'adaptive_focused':
        return CreditOverlay(ShockAdaptiveFocused(core))
    raise ValueError(f'Unknown bot: {name}')


def load_manifest(source):
    rows = json.loads((source/'days.json').read_text(encoding='utf8'))
    if not isinstance(rows, list) or not rows:
        raise ValueError('Expected a nonempty days.json manifest')
    seen = set()
    for row in rows:
        date.fromisoformat(row['fictional_date'])
        scenario, seed = row['scenario'], row['seed']
        if scenario not in CASES or type(seed) is not int or seed < 0:
            raise ValueError('Invalid scenario or seed in the source manifest')
        key = (scenario, seed)
        if key in seen:
            raise ValueError(f'Duplicate case: {key}')
        seen.add(key)
    return sorted(rows, key=lambda row: (row['fictional_date'], row['scenario'], row['seed']))


def replay_session(source, row, engines):
    path = source/f"{row['scenario']}-{row['seed']}.jsonl.gz"
    history, previous, digest = [], None, hashlib.sha256()
    with gzip.open(path, 'rb') as stream:
        for raw in stream:
            digest.update(raw)
            snap = json.loads(raw)
            if snap['source'] != SOURCE:
                raise ValueError(f'Unsupported source: {path.name}')
            now = datetime.fromisoformat(snap['timestamp'])
            if (now.tzinfo is None or now.date().isoformat() != row['fictional_date']
                    or previous is not None and now <= previous):
                raise ValueError(f'Invalid snapshot chronology: {path.name}')
            previous = now
            bar = snap['bars'][-1]
            history.append({**bar, 'timestamp': bar['time']})
            quotes = snap['options']
            ctx = {'now_dt': now, 'now_clock': now.strftime('%H:%M:%S'), 'spot': bar['close'],
                   'vix': float(snap['vix']), 'is_open': snap['market_open'] is True,
                   'active_expiry': quotes[0]['expiry'],
                   'chain': {f"{int(q['strike'])}_{q['kind']}":q for q in quotes}}
            for engine in engines.values():
                engine.step(ctx, history)
    if digest.hexdigest() != row['sha256'] or len(history) != row['snapshots']:
        raise ValueError(f'Source hash or length mismatch: {path.name}')


def audit_positions(opening, trades, spreads, expected):
    """Verify cash, fees and sequencing for completed sessions."""
    events = []
    for trade in trades:
        if trade['qty'] != LOT:
            raise AssertionError('Long trade must use one lot')
        entry, exit_ = trade['entry_price'], trade['exit_price']
        cost = entry*LOT+ROUND_TRIP_FEE/2
        net = round((exit_-entry)*LOT-ROUND_TRIP_FEE, 2)
        events.append((trade['entered_at'], trade['exit_time'], cost, net, trade['net_pnl']))
    for spread in spreads:
        events.append((spread['open_time'], spread['exit_time'], spread['max_loss'],
                       spread['net_pnl'], spread['net_pnl']))
    balance, previous = opening, ''
    for entered, exited, reserved, net, recorded in sorted(events):
        if previous > entered or entered >= exited or reserved > balance+.01 or net != recorded:
            raise AssertionError('Paper fill sequence or cash reserve does not reconcile')
        previous = exited
        balance = round(balance+net, 2)
        if balance < -.01:
            raise AssertionError('Negative modeled cash')
    if abs(balance-expected) > .01:
        raise AssertionError('Paper session wallet does not reconcile')


def aggregate(rows, scheduled):
    complete = [row for row in rows if row['complete']]
    outcomes = Counter(row['outcome'] for row in rows)
    won = sum(row['winning_trades'] for row in complete)
    lost = sum(row['losing_trades'] for row in complete)
    flat = sum(row['flat_trades'] for row in complete)
    return {'sessions': scheduled, 'completed': len(complete), 'wins': outcomes['win'],
            'losses': outcomes['loss'], 'no_trade': outcomes['no_trade'], 'flat': outcomes['flat'],
            'unresolved': outcomes['unresolved'], 'not_reached': scheduled-len(rows),
            'session_win_pct': round(100*outcomes['win']/scheduled, 2) if scheduled else None,
            'winning_trades': won, 'losing_trades': lost, 'flat_trades': flat,
            'trade_win_pct': round(100*won/(won+lost+flat), 2) if won+lost+flat else None,
            'net': round(sum(row['net'] for row in complete), 2)}


def run(source, output, start_wallet, names=BOTS, *, progress=None):
    if (not isfinite(start_wallet) or start_wallet <= 0 or not names or len(set(names)) != len(names)
            or not set(names).issubset(BOTS)):
        raise ValueError('Choose valid distinct bots and a positive starting wallet')
    source, output = Path(source).resolve(), Path(output).resolve()
    if output.exists():
        raise FileExistsError(output)
    inputs = load_manifest(source)
    wallets = dict.fromkeys(names, start_wallet)
    peaks, drawdowns = wallets.copy(), dict.fromkeys(names, 0.0)
    halted, days, all_trades = set(), [], []
    scenario_counts = Counter(row['scenario'] for row in inputs)
    for sequence, row in enumerate(inputs, 1):
        engines = {name: strategy(name, PaperAccount(wallets[name], initial_wallet=(
                   wallets[name] if name == 'adaptive_focused' else start_wallet)))
                   for name in names if name not in halted}
        replay_session(source, row, engines)
        for name, engine in engines.items():
            core = engine.core
            spreads = getattr(engine, 'closed_spreads', [])
            longs = list(reversed(core.trades_history))
            open_spread = getattr(engine, 'spread', None)
            complete = core.current_trade is None and open_spread is None
            pnls = [trade['net_pnl'] for trade in longs+spreads]
            realized = round(sum(pnls), 2)
            opening = wallets[name]
            if abs(realized-core.day_pnl) > .01 or abs(opening+realized-core.wallet) > .01:
                raise AssertionError('Paper wallet balance does not reconcile')
            wallets[name] = core.wallet
            if complete:
                audit_positions(opening, longs, spreads, core.wallet)
                peaks[name] = max(peaks[name], core.wallet)
                drawdowns[name] = max(drawdowns[name], round(peaks[name]-core.wallet, 2))
            else:
                halted.add(name)
            outcome = ('unresolved' if not complete else 'win' if realized > 0 else 'loss' if realized < 0
                       else 'flat' if pnls else 'no_trade')
            meta = {'sequence': sequence, 'date': row['fictional_date'], 'scenario': row['scenario'],
                    'seed': row['seed'], 'bot': name}
            days.append({**meta, 'opening': opening, 'net': realized, 'closing_realized': core.wallet,
                         'outcome': outcome, 'winning_trades': sum(p > 0 for p in pnls),
                         'losing_trades': sum(p < 0 for p in pnls), 'flat_trades': sum(p == 0 for p in pnls),
                         'closed_long_trades': len(longs), 'closed_spreads': len(spreads), 'complete':complete})
            all_trades.extend({**meta,'type':'long',**trade} for trade in longs)
            all_trades.extend({**meta,'type':'credit_condor',**trade} for trade in spreads)
        if progress:
            progress(sequence, len(inputs))

    grouped = defaultdict(list)
    for day in days:
        grouped[day['bot'], day['scenario']].append(day)
        grouped[day['bot'], 'overall'].append(day)
    summary = [{'bot': name, **aggregate(grouped[name,'overall'],len(inputs)),
                'ending_realized_balance':wallets[name], 'max_closing_drawdown':drawdowns[name],
                'status':'unresolved_position' if name in halted else 'finished'} for name in names]
    scenarios = [{'bot':name, 'scenario':scenario, **aggregate(grouped[name,scenario],total)}
                 for name in names for scenario,total in sorted(scenario_counts.items())]
    output.mkdir(parents=True, exist_ok=False)
    for filename, rows in [('summary',summary),('sessions',days),('scenarios',scenarios)]:
        with (output/f'{filename}.csv').open('x', encoding='utf8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0])); writer.writeheader(); writer.writerows(rows)
    for filename, rows in [('trades',all_trades),('protocol',{'source':SOURCE,'starting_wallet':start_wallet,
                            'sessions':len(inputs),'bots':list(names),'manifest_sha256':hashlib.sha256(
                            (source/'days.json').read_bytes()).hexdigest()})]:
        (output/f'{filename}.json').write_text(json.dumps(rows,indent=2), encoding='utf8')
    return summary
