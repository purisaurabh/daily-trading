"""EMA 9/21 cross. The first defined bar is a state, not a cross."""

from india.backtesting.strategies.base import stop_target_fields, Strategy
from india.scanner.indicators import ema_crossover


class EmaCrossoverStrategy(Strategy):
    name = "ema_crossover"

    def warmup_bars(self, config):
        return int(config.get("slow", 21))

    def on_bar(self, ctx):
        config = ctx["config"]
        closes = [bar.close for bar in ctx["bars"]]
        fast = int(config.get("fast", 9))
        slow = int(config.get("slow", 21))
        if fast >= slow or len(closes) < slow:
            return []
        signals = ema_crossover(closes, fast, slow)
        last = signals[-1]
        out = []
        fields = stop_target_fields(config)
        if last == "bearish_cross" and ctx.get("position_open"):
            fields = dict(fields)
            fields.update({"action": "exit", "reason": "ema_bearish_cross"})
            out.append(fields)
        elif last == "bullish_cross" and not ctx.get("position_open"):
            fields = dict(fields)
            fields.update({"action": "enter_long", "reason": "ema_bullish_cross"})
            out.append(fields)
        return out
