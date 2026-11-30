"""Offline Shock Core challenger using observed direction, reversals and source quotes."""
from collections import Counter, deque
from datetime import datetime
from math import sqrt

from .execution import LOT, ROUND_TRIP_FEE, paper_quote


class ShockAdaptive:
    """One-lot options research with a separate wallet and a fresh bid on exit."""

    def __init__(self, core):
        self.core = core
        self.counts = Counter()
        self.hedge = None
        self.hedged = ()
        self.hedge_trades = ()
        self.recent_iv = deque(maxlen=8)

    def step(self, ctx, history):
        self.recent_iv.append(ctx['vix'])
        if not ctx['is_open']:
            return
        if self.core.current_trade:
            self._manage(ctx)
            return
        now = ctx['now_dt']
        last_exit = self.core.last_exit_time
        if (ctx['now_clock'] >= '15:02:00' or self.core.day_pnl <= -5000
                or (last_exit is not None and (now-last_exit).total_seconds() < 180)
                or len(history) < 21):
            return

        recent = history[-21:]
        stamps = [datetime.fromisoformat(bar['timestamp']) for bar in recent]
        if ((now-stamps[-1]).total_seconds() != 60
                or any((b-a).total_seconds() != 60 for a, b in zip(stamps, stamps[1:]))):
            self.counts['invalid_candle_window'] += 1
            return
        closes = [bar['close'] for bar in history[-100:]]
        changes = [b-a for a, b in zip(closes, closes[1:])]
        last_twenty = changes[-20:]
        square_sum = sum(change*change for change in last_twenty)
        rms = sqrt(square_sum/20)
        spot = closes[-1]
        if (rms < 1.5 or max(map(abs, changes[-7:])) > spot*.002
                or max(self.recent_iv)-min(self.recent_iv) > 2):
            return

        strength = sum(last_twenty)/sqrt(square_sum)
        direction = 1 if strength > 0 else -1
        last_four = sum(changes[-4:])
        longer = direction*sum(changes[-40:])
        from_open = direction*(spot-history[0]['close'])
        strong = ((abs(strength) >= 2.5 and longer > max(30, rms*4))
                  or (from_open > 90 and longer > 37 and abs(strength) > 1.45))

        low, high = min(closes), max(closes)
        width = high-low
        reversal = 1 if last_four > 0 else -1
        room = ((low+high)/2-spot)*reversal
        persistence = sum(a*b for a, b in zip(last_twenty, last_twenty[1:]))/square_sum
        in_range = (len(history) >= 61 and persistence >= .63 and width >= 58
                    and abs(longer) < width*.86 and room >= max(12, width*.13)
                    and abs(last_four) > 2)
        if in_range:
            direction, strong = reversal, False
            forecast_move = room*.70
        else:
            if abs(strength) < 1.2 or last_four*direction < max(4, rms*.75):
                return
            forecast_move = abs(strength)*rms*2.5
        if self.core.day_pnl >= 50 and not strong:
            return

        kind = 'CE' if direction > 0 else 'PE'
        eligible = []
        for key, quote in ctx['chain'].items():
            if (quote['kind'] != kind or quote['expiry'] != ctx['active_expiry']
                    or abs(quote['strike']-spot) > 235):
                continue
            ask = paper_quote(quote, 'buy', now, greeks=True)
            if ask is None or ask <= 5 or ask*LOT + ROUND_TRIP_FEE > self.core.wallet:
                continue
            delta = quote['delta']*direction
            bid = paper_quote(quote, 'sell', now)
            if bid is not None and delta > .18:
                eligible.append((abs(delta-.69), abs(quote['strike']-spot), key, quote, ask, bid, delta))
        if not eligible:
            return
        _, _, key, quote, ask, bid, delta = min(eligible, key=lambda value: value[:3])
        expected = forecast_move*delta
        if expected < 1.35*(ask-bid+ROUND_TRIP_FEE/LOT):
            return

        net_target = 130/LOT/ask
        target = .55 if strong else max(net_target, .14)
        if in_range:
            target = min(target, max(net_target, expected*.72/ask))
        setup = 'range_reversal' if in_range else 'trend_runner' if strong else 'momentum'
        self._open_trade(now, key, quote, ask, setup, target)

    def _open_trade(self, now, key, quote, ask, setup, target):
        self.core.trade_count += 1
        self.core.current_trade = {
            'trade_id': f'T{self.core.trade_count}_{now:%H%M%S}',
            'strike_val': quote['strike'], 'kind': quote['kind'], 'expiry': quote['expiry'],
            'qty': LOT, 'entered_at': now.isoformat(), 'entry_price': ask,
            'current_price': ask, 'peak_price': ask, 'target_return': target,
            'contract': quote['key'], 'chain_key': key, 'setup': setup,
        }
        self.counts[setup] += 1

    def _manage(self, ctx):
        trade = self.core.current_trade
        quote = ctx['chain'].get(trade['chain_key'])
        if (quote is None or quote.get('key') != trade['contract']
                or quote.get('expiry') != trade['expiry']):
            return
        now = ctx['now_dt']
        bid = paper_quote(quote, 'sell', now)
        if bid is None:
            self.counts['exit_quote_unavailable'] += 1
            return
        trade['current_price'] = bid
        trade['peak_price'] = max(bid, trade['peak_price'])
        entry = trade['entry_price']
        ret = bid/entry-1
        peak = trade['peak_price']/entry-1
        age = (now-datetime.fromisoformat(trade['entered_at'])).total_seconds()/60
        reason = self._exit_reason(ctx['now_clock'], trade, ret, peak, age)
        if reason:
            closed = self.core.force_exit_trade(reason, exit_time=now.isoformat())
            self.core.last_exit_time = now
            return closed

    def _exit_reason(self, clock, trade, ret, peak, age):
        setup = trade['setup']
        if ret <= -.045:
            return 'ADAPTIVE_STOP'
        if ret >= trade['target_return']:
            return 'ADAPTIVE_TARGET'
        if setup == 'trend_runner' and peak >= .07 and ret < max(.036, peak*.62):
            return 'ADAPTIVE_TRAIL'
        if (setup == 'range_reversal' and age >= 18) or (setup == 'momentum' and age >= 50):
            return 'ADAPTIVE_TIMEOUT'
        if clock >= '15:15:00':
            return 'EOD_SQUAREOFF'


class ShockAdaptivePlus(ShockAdaptive):
    """Add quiet-range entries and profit protection for small momentum trades."""

    def __init__(self, core):
        super().__init__(core)
        self.session_low = float('inf')
        self.session_high = 0
        self.range_net = 0

    def step(self, ctx, history):
        if not history:
            return
        spot = history[-1]['close']
        self.session_low = min(self.session_low, spot)
        self.session_high = max(self.session_high, spot)
        was_in_trade = self.core.current_trade is not None
        super().step(ctx, history)
        if was_in_trade or self.core.current_trade or not ctx['is_open']:
            return
        if (ctx['now_clock'] >= '15:10:00' or self.core.day_pnl <= -5000
                or self.counts['narrow_reversal'] >= 3 or self.range_net >= 40
                or self.session_high-self.session_low > 24 or len(history) < 35
                or max(self.recent_iv)-min(self.recent_iv) > 2):
            return
        self._enter_narrow(ctx, history[-35:])

    def _enter_narrow(self, ctx, bars):
        now = ctx['now_dt']
        stamps = [datetime.fromisoformat(bar['timestamp']) for bar in bars]
        if ((now-stamps[-1]).total_seconds() != 60
                or any((b-a).total_seconds() != 60 for a, b in zip(stamps, stamps[1:]))):
            return
        closes = [bar['close'] for bar in bars]
        low, high = min(closes), max(closes)
        width, spot = high-low, closes[-1]
        if not 2 <= width <= 20:
            return
        moves = [b-a for a, b in zip(closes[::2], closes[2::2])]
        persistence = sum(a*b for a, b in zip(moves, moves[1:]))
        move_energy = sum(move*move for move in moves)
        # Two-minute moves give a quieter read on whether the range arcs persist.
        if not move_energy or persistence < .45 * move_energy:
            return
        position = (spot-low)/width
        if position <= .35 and spot > closes[-2]:
            kind, direction, room = 'CE', 1, high-spot
        elif position >= .65 and spot < closes[-2]:
            kind, direction, room = 'PE', -1, spot-low
        else:
            return

        best = None
        for key, quote in ctx['chain'].items():
            if quote['kind'] != kind or quote['expiry'] != ctx['active_expiry']:
                continue
            ask = paper_quote(quote, 'buy', now, greeks=True)
            if ask is None or ask <= 5 or ask*LOT+ROUND_TRIP_FEE > self.core.wallet:
                continue
            bid = paper_quote(quote, 'sell', now)
            delta = direction*quote['delta']
            if bid is None or delta <= 0:
                continue
            expected = (room*.80*delta-(ask-bid))*LOT-ROUND_TRIP_FEE
            if expected >= 40 and (best is None or (expected, key) > best[:2]):
                best = (expected, key, quote, ask)
        if best:
            _, key, quote, ask = best
            self._open_trade(now, key, quote, ask, 'narrow_reversal', None)

    def _manage(self, ctx):
        closed = super()._manage(ctx)
        if closed and closed['setup'] == 'narrow_reversal':
            self.range_net = round(self.range_net+closed['net_pnl'], 2)

    def _exit_reason(self, clock, trade, ret, peak, age):
        current_net = round((trade['current_price']-trade['entry_price'])*LOT-ROUND_TRIP_FEE, 2)
        if trade['setup'] == 'narrow_reversal':
            if current_net+self.range_net >= 40:
                return 'NARROW_TARGET'
            if current_net <= -235:
                return 'NARROW_STOP'
            if self.session_high-self.session_low > 24:
                return 'NARROW_EXPANSION'
            if clock >= '15:15:00':
                return 'EOD_SQUAREOFF'
            if age >= 24:
                return 'NARROW_TIMEOUT'
            return None
        if trade['setup'] == 'momentum':
            peak_net = (trade['peak_price']-trade['entry_price'])*LOT-ROUND_TRIP_FEE
            if (peak_net >= 450 and current_net <= peak_net*.5
                    and self.core.day_pnl+current_net >= 50):
                return 'MOMENTUM_PROTECTION'
        return super()._exit_reason(clock, trade, ret, peak, age)


class ShockAdaptiveLock(ShockAdaptivePlus):
    """Take a positive session when an open momentum move loses direction."""

    lock_bars = 41
    lock_minimum = 300

    def __init__(self, core):
        super().__init__(core)
        self.locked = False
        self.closes = ()

    def step(self, ctx, history):
        if self.locked:
            return
        trade = self.core.current_trade
        if trade and trade['setup'] == 'momentum':
            self.closes = tuple(bar['close'] for bar in history[-self.lock_bars:])
        super().step(ctx, history)

    def _exit_reason(self, clock, trade, ret, peak, age):
        if trade['setup'] == 'momentum' and self.closes:
            net = round((trade['current_price']-trade['entry_price'])*LOT-ROUND_TRIP_FEE, 2)
            if round(self.core.day_pnl+net, 2) >= self.lock_minimum:
                direction = 1 if trade['kind'] == 'CE' else -1
                if self._weak_direction(direction):
                    self.locked = True
                    self.counts['session_profit_lock'] += 1
                    return 'SESSION_PROFIT_LOCK'
        return super()._exit_reason(clock, trade, ret, peak, age)

    def _weak_direction(self, direction):
        width = max(self.closes)-min(self.closes)
        move = direction*(self.closes[-1]-self.closes[0])
        return (move/width if width else 0) <= .85


class ShockAdaptiveTrendLock(ShockAdaptiveLock):
    """Keep momentum active when completed candles show sustained direction."""

    lock_bars = 91
    lock_minimum = 400

    def _weak_direction(self, direction):
        # Use up to 90 completed changes from this session. A sideways path
        # can cover a wide range without making much progress in the trade direction.
        path = sum(abs(b-a) for a,b in zip(self.closes, self.closes[1:]))
        move = direction*(self.closes[-1]-self.closes[0])
        return (move/path if path else 0) <= .35
