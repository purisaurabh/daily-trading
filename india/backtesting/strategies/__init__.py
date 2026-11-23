"""Long-only signal rules. on_bar receives only the candles that have already closed."""

from india.backtesting.data import DataError
from india.backtesting.strategies.base import Strategy, validate_strategy_interval
from india.backtesting.strategies.ema_crossover import EmaCrossoverStrategy
from india.backtesting.strategies.orb import OrbStrategy, opening_range_bounds
from india.backtesting.strategies.orb_vwap import OrbVwapStrategy
from india.backtesting.strategies.rsi_recovery import RsiRecoveryStrategy, recovery_action
from india.backtesting.strategies.vwap_breakout import VwapBreakoutStrategy

STRATEGIES = {
    "orb": OrbStrategy,
    "vwap": VwapBreakoutStrategy,
    "ema_crossover": EmaCrossoverStrategy,
    "rsi": RsiRecoveryStrategy,
    "orb_vwap": OrbVwapStrategy,
}


def build_strategy(name):
    if name not in STRATEGIES:
        raise DataError("unknown strategy %s" % name)
    return STRATEGIES[name]()


__all__ = [
    "STRATEGIES",
    "Strategy",
    "build_strategy",
    "validate_strategy_interval",
    "opening_range_bounds",
    "recovery_action",
    "OrbStrategy",
    "OrbVwapStrategy",
    "VwapBreakoutStrategy",
    "EmaCrossoverStrategy",
    "RsiRecoveryStrategy",
]
