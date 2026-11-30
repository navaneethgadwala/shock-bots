"""Paper quote rules and the single-session cash ledger."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite


IST = timezone(timedelta(hours=5, minutes=30), 'IST')
LOT = 65
ROUND_TRIP_FEE = 60.0
SLIPPAGE_TICKS = 2


def number(value):
    if isinstance(value, bool) or not isfinite(float(value)):
        raise ValueError('Invalid market number')
    return float(value)


def fresh(value, now, age=5):
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            stamp = datetime.fromtimestamp(number(value)/1000, timezone.utc)
        else:
            stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return stamp.tzinfo is not None and -1 <= (now-stamp).total_seconds() <= age
    except (ValueError, TypeError, OverflowError):
        return False


def tick_price(price, tick, buy):
    tick = Decimal(str(number(tick)))
    if tick <= 0 or number(price) <= 0:
        raise ValueError('Nonpositive price or tick')
    rounding = ROUND_CEILING if buy else ROUND_FLOOR
    units = (Decimal(str(price))/tick).to_integral_value(rounding=rounding)
    return float(units*tick)


def paper_quote(quote, side, now, *, greeks=False):
    """Return an executable modeled price for one lot, or None."""
    if side not in ('buy', 'sell'):
        raise ValueError('Unknown order side')
    try:
        if not isinstance(quote, dict) or quote.get('synthetic_derivation') or int(quote['lot']) != LOT:
            return None
        if not fresh(quote['quote_time'], now):
            return None
        bid, tick = number(quote['bid']), number(quote['tick'])
        if bid <= 0 or tick <= 0:
            return None
        if side == 'sell':
            if int(quote['bid_qty']) < LOT:
                return None
            return tick_price(max(tick, bid-SLIPPAGE_TICKS*tick), tick, False)
        ask = number(quote['ask'])
        if (not fresh(quote['last_trade_time'], now) or bid > ask or (ask-bid)/ask > .025
                or int(quote['ask_qty']) < LOT):
            return None
        if greeks and (not fresh(quote['greeks_time'], now)
                       or not 5 <= number(quote['iv']) <= 60
                       or not 0 < abs(number(quote['delta'])) <= 1):
            return None
        return tick_price(ask+SLIPPAGE_TICKS*tick, tick, True)
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None


class PaperAccount:
    """Cash and positions local to a single fictional session."""

    def __init__(self, balance, *, initial_wallet=None):
        self.initial_wallet = balance if initial_wallet is None else initial_wallet
        self.wallet = balance
        self.day_pnl = 0.0
        self.trade_count = 0
        self.current_trade = None
        self.trades_history = []
        self.last_exit_time = None

    def force_exit_trade(self, reason, *, exit_time):
        trade = self.current_trade
        if trade is None:
            return None
        gross = (trade['current_price']-trade['entry_price'])*trade['qty']
        net = round(gross-ROUND_TRIP_FEE, 2)
        closed = deepcopy(trade)
        closed.update(exit_price=trade['current_price'], exit_reason=reason,
                      exit_time=exit_time, net_pnl=net, gross_pnl=round(gross, 2))
        self.day_pnl = round(self.day_pnl+net, 2)
        self.wallet = round(self.wallet+net, 2)
        self.trades_history.insert(0, closed)
        self.current_trade = None
        self.last_exit_time = datetime.fromisoformat(exit_time)
        return closed
