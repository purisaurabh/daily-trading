"""Session VWAP cross from at or below VWAP to above it."""

from india.backtesting.strategies.base import stop_target_fields, volume_ok, Strategy
from india.scanner.indicators import vwap


class VwapBreakoutStrategy(Strategy):
    name = "vwap"

    def warmup_bars(self, config):
        return 2

    def on_bar(self, ctx):
        bars = ctx["bars"]
        if len(bars) < 2:
            return []
        values = vwap(bars)
        current = bars[-1]
        previous = bars[-2]
        if previous.ts.date() != current.ts.date():
            return []
        if values[-1] is None or values[-2] is None:
            return []
        if not (previous.close <= values[-2] and current.close > values[-1]):
            return []
        if not volume_ok(bars, ctx["config"]):
            return []
        signal = stop_target_fields(ctx["config"])
        signal.update({"action": "enter_long", "reason": "vwap_cross"})
        return [signal]
