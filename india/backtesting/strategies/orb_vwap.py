"""Opening-range breakout that also closes above session VWAP."""

from india.backtesting.strategies.base import Strategy
from india.backtesting.strategies.orb import orb_signal, OrbStrategy


class OrbVwapStrategy(Strategy):
    name = "orb_vwap"

    def warmup_bars(self, config):
        return OrbStrategy().warmup_bars(config)

    def on_bar(self, ctx):
        return orb_signal(ctx, require_vwap=True)
