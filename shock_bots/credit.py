"""Paper-only credit spreads used by the fixed experimental strategy."""

from dataclasses import dataclass
from datetime import datetime
from math import sqrt

from .execution import LOT, ROUND_TRIP_FEE, paper_quote


MAX_RISK = 12_500
PROFIT_EXIT = 450
SESSION_LOCK = 150
HOLD_MINUTES = 180


@dataclass(frozen=True)
class _Leg:
    chain_key: str
    contract: str
    expiry: str
    sign: int


@dataclass(frozen=True)
class _Condor:
    legs: tuple[_Leg, ...]
    credit: float
    immediate_cost: float
    max_loss: float
    short_vega: float
    short_theta: float
    delta: float
    gamma: float


@dataclass(frozen=True)
class _Position:
    opened: datetime
    condor: _Condor
    opening_legs: list[dict]
    quoted_iv: float
    realized_vol: float
    estimated_edge: float


def _estimate_volatility(history):
    if len(history) < 22:
        return None
    prices = [bar['close'] for bar in history[-22:]]
    returns = [(b-a)/a for a, b in zip(prices, prices[1:])]
    mean = sum(returns)/len(returns)
    sigma = sqrt(sum((value-mean)**2 for value in returns)/len(returns))
    if sigma <= 0:
        return None
    drift = min(sigma, max(-sigma, mean))*prices[-1]
    realized_vol = 100*sigma*sqrt(252*375)
    return realized_vol, drift, sigma*prices[-1]


def _build_condor(legs, width, prices):
    quoted_legs = [(sign, key, *prices[key]) for key, sign in legs]
    if len({quote['expiry'] for _, _, quote, _, _ in quoted_legs}) != 1:
        return None
    fees = len(legs)*ROUND_TRIP_FEE
    credit = sum(bid if sign < 0 else -ask for sign, _, _, bid, ask in quoted_legs)*LOT
    if credit <= fees:
        return None
    max_loss = width*LOT-credit+fees
    if not 0 < max_loss <= MAX_RISK:
        return None
    flat_debit = sum(ask if sign < 0 else -bid for sign, _, _, bid, ask in quoted_legs)*LOT
    immediate_cost = flat_debit-credit+fees
    short_vega = -sum(sign*quote['vega'] for sign, _, quote, _, _ in quoted_legs)
    short_theta = sum(sign*quote['theta'] for sign, _, quote, _, _ in quoted_legs)
    if short_vega <= 0 or short_theta <= 0 or immediate_cost > min(450, max_loss*.25):
        return None
    delta = sum(sign*quote['delta'] for sign, _, quote, _, _ in quoted_legs)
    gamma = sum(sign*quote['gamma'] for sign, _, quote, _, _ in quoted_legs)
    specs = tuple(_Leg(key, quote['key'], quote['expiry'], sign) for sign, key, quote, _, _ in quoted_legs)
    return _Condor(specs, credit, immediate_cost, max_loss, short_vega, short_theta, delta, gamma)


def _condor_candidates(now, chain, spot):
    prices = {}
    for key, quote in chain.items():
        ask = paper_quote(quote, 'buy', now, greeks=True)
        bid = paper_quote(quote, 'sell', now)
        if ask is not None and bid is not None:
            prices[key] = quote, bid, ask

    pairs = {'CE': [], 'PE': []}
    for key, (quote, _, _) in prices.items():
        if not .17 <= abs(quote['delta']) <= .64 or abs(quote['strike']-spot) > 200:
            continue
        kind = quote['kind']
        for hedge_key, (hedge, _, _) in prices.items():
            if hedge['kind'] != kind or hedge['expiry'] != quote['expiry']:
                continue
            width = (hedge['strike']-quote['strike'])*(1 if kind == 'CE' else -1)
            if 50 <= width <= 300:
                pairs[kind].append((quote['strike'], width, ((key, -1), (hedge_key, 1))))

    # Keep put/then-call enumeration stable for candidates with identical scores.
    for put, put_width, puts in pairs['PE']:
        for call, call_width, calls in pairs['CE']:
            if put <= call and put_width == call_width:
                candidate = _build_condor(puts+calls, put_width, prices)
                if candidate is not None:
                    yield candidate


def _execution_prices(ctx, legs, *, closing):
    fills = []
    for leg in legs:
        quote = ctx['chain'].get(leg.chain_key)
        if quote is None or quote['key'] != leg.contract or quote['expiry'] != leg.expiry:
            return None
        buy = (leg.sign > 0) != closing
        side = 'buy' if buy else 'sell'
        fill = paper_quote(quote, side, ctx['now_dt'], greeks=not closing and buy)
        if fill is None:
            return None
        fills.append({'option_key': leg.contract, 'strike': quote['strike'], 'kind': quote['kind'],
                      'expiry': leg.expiry, 'quantity': LOT, 'side': side, 'fill': fill,
                      'cash_flow': fill*LOT*(-1 if buy else 1)})
    return fills


class CreditOverlay:
    """Allow one defined-risk, same-expiry four-leg paper position per session."""

    def __init__(self, engine):
        self.engine = engine
        self.core = engine.core
        self.spread = None
        self.closed_spreads = []
        self.spread_started = False

    def step(self, ctx, history):
        if self.engine.cessation:
            return
        if self.spread is not None:
            self._manage_spread(ctx)
            return
        if not self._open_spread(ctx, history):
            self.engine.step({**ctx, 'history': history}, history)

    def _open_spread(self, ctx, history):
        now = ctx['now_dt']
        if (self.core.current_trade is not None or self.spread_started or not ctx['is_open']
                or self.core.day_pnl > 50 or ctx['active_expiry'] == str(now.date())
                or not '09:39:00' <= ctx['now_clock'] < '13:55:00'):
            return False
        stats = _estimate_volatility(history)
        if stats is None:
            return False
        rv, drift, sigma = stats
        chain = ctx['chain']
        quoted = [quote['iv'] for quote in chain.values() if .22 <= abs(quote.get('delta', 0)) <= .68]
        iv = sum(quoted)/len(quoted) if quoted else ctx['vix']
        if iv < max(24, 2.2*rv):
            return False

        # The score estimates net premium decay after movement and immediate costs.
        # Actual P&L comes only from observed executable legs.
        best = None
        horizon = 100
        iv_reversion = max(0, (iv-max(8, rv))*.55)
        movement = sigma*sqrt(horizon)
        for candidate in _condor_candidates(now, chain, ctx['spot']):
            if candidate.max_loss > min(self.core.wallet, self.core.initial_wallet*.50):
                continue
            theta = candidate.short_theta*horizon/1440
            directional = max(0, abs(candidate.delta)*movement*.45-candidate.delta*drift*10)
            gamma_cost = max(0, -.5*candidate.gamma*movement*movement)
            edge = (iv_reversion*candidate.short_vega+theta-directional-gamma_cost)*LOT-candidate.immediate_cost
            if edge >= 180 and (best is None or edge > best[0]):
                best = edge, candidate
        if best is None:
            return False

        edge, condor = best
        fills = _execution_prices(ctx, condor.legs, closing=False)
        if fills is None or abs(condor.credit-sum(fill['cash_flow'] for fill in fills)) >= .011:
            raise AssertionError('The condor opening legs must reconcile to the selected quote snapshot')
        self.spread_started = True
        self.spread = _Position(now, condor, fills, iv, rv, edge)
        return True

    def _manage_spread(self, ctx):
        self.engine.recent_iv.append(ctx['vix'])
        self.engine.session_low = min(self.engine.session_low, ctx['spot'])
        self.engine.session_high = max(self.engine.session_high, ctx['spot'])
        if not ctx['is_open']:
            return

        position = self.spread
        condor = position.condor
        closing = _execution_prices(ctx, condor.legs, closing=True)
        if closing is None:
            return
        now = ctx['now_dt']
        fees = len(condor.legs)*ROUND_TRIP_FEE
        debit = sum(fill['fill']*-leg.sign*LOT for fill, leg in zip(closing, condor.legs))
        net = round(condor.credit-debit-fees, 2)
        age = (now-position.opened).total_seconds()/60
        if net >= PROFIT_EXIT:
            reason = 'CONDOR_PROFIT'
        elif net <= -max(580, condor.max_loss*.16):
            reason = 'CONDOR_STOP'
        elif age >= HOLD_MINUTES or ctx['now_clock'] >= '15:15:00':
            reason = 'CONDOR_TIMED_EXIT'
        else:
            return

        cash_flow = sum(fill['cash_flow'] for fill in position.opening_legs+closing)
        if abs(cash_flow-fees-net) >= .011:
            raise AssertionError('The condor leg ledger must reconcile to net P&L')
        self.core.day_pnl = round(self.core.day_pnl+net, 2)
        self.core.wallet = round(self.core.wallet+net, 2)
        self.core.last_exit_time = now
        self.closed_spreads.append({'setup': 'iv_credit_condor', 'open_time': position.opened.isoformat(),
                                    'exit_time': now.isoformat(), 'exit_reason': reason, 'net_pnl': net,
                                    'opening_legs': position.opening_legs, 'closing_legs': closing, 'fees': fees,
                                    'iv': position.quoted_iv, 'rv': position.realized_vol,
                                    'edge': round(position.estimated_edge, 2), 'credit': round(condor.credit, 2),
                                    'max_loss': round(condor.max_loss, 2),
                                    'within_modeled_expiry_risk': net >= -condor.max_loss})
        self.spread = None
        if self.core.day_pnl >= SESSION_LOCK:
            self.engine.cessation = True
