"""Fixed expiry selection and selective exits used by the confirmation run."""
from math import sqrt

from .adaptive import ShockAdaptivePlus
from .execution import LOT, ROUND_TRIP_FEE, paper_quote


class ShockAdaptiveFocused(ShockAdaptivePlus):
    """Adaptive long trades for the experimental five-scenario variant."""

    profit_threshold = 150

    def __init__(self, core):
        super().__init__(core)
        self.cessation = False
        self.context = None
        self.history = ()

    def step(self, ctx, history):
        if self.cessation:
            return
        self.context, self.history = ctx, history
        super().step(ctx, history)

    def _open_trade(self, now, key, quote, ask, setup, target):
        same_day = self.context['active_expiry'] == now.date().isoformat()
        if not same_day or setup not in ('momentum', 'trend_runner'):
            return super()._open_trade(now, key, quote, ask, setup, target)

        spot = self.history[-1]['close']
        direction = 1 if quote['kind'] == 'CE' else -1
        expected_move = max(direction*(spot-self.history[-9]['close'])*.7, 6)
        best = None
        for name, candidate in self.context['chain'].items():
            if (candidate['kind'] != quote['kind'] or candidate['expiry'] != quote['expiry']
                    or abs(candidate['strike']-spot) > 350):
                continue
            delta = direction*candidate.get('delta', 0)
            if not .70 <= delta <= .985:
                continue
            buy = paper_quote(candidate, 'buy', now, greeks=True)
            sell = paper_quote(candidate, 'sell', now)
            if sell is None or buy is None or buy <= 5 or buy*LOT+ROUND_TRIP_FEE > self.core.wallet:
                continue
            friction = buy-sell+ROUND_TRIP_FEE/LOT
            edge = expected_move*delta-max(0, -candidate['theta'])*20/1440-friction
            if best is None or (edge, name) > best[:2]:
                best = edge, name, candidate, buy
        if best is None or best[0] <= 0:
            self.counts['no_positive_premium_room'] += 1
            return
        _, name, candidate, buy = best
        super()._open_trade(now, name, candidate, buy, setup, target*ask/buy)
        self.counts['premium_risk_strike'] += 1

    def _exit_reason(self, clock, trade, ret, peak, age):
        if trade['setup'] not in ('narrow_reversal', 'range_reversal') and len(self.history) >= 21:
            same_day = trade['expiry'] == self.context['now_dt'].date().isoformat()
            target = self.profit_threshold*(.75 if same_day else 1)
            net = round((trade['current_price']-trade['entry_price'])*LOT-ROUND_TRIP_FEE, 2)
            if round(self.core.day_pnl+net, 2) >= target and (same_day or self._weak_trend(trade)):
                self.cessation = True
                return 'FOCUSED_SESSION_PROFIT'
        return super()._exit_reason(clock, trade, ret, peak, age)

    def _weak_trend(self, trade):
        closes = [bar['close'] for bar in self.history[-91:]]
        side = 1 if trade['kind'] == 'CE' else -1
        path = sum(abs(b-a) for a,b in zip(closes, closes[1:]))
        direction = side*(closes[-1]-closes[0])/path if path else 0
        near = closes[-21:]
        energy = sum((b-a)**2 for a,b in zip(near, near[1:]))
        momentum = side*(closes[-1]-near[0])/sqrt(energy) if energy else 0
        return direction <= .55 and momentum < 3
