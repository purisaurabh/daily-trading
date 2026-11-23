"""RSI recovery. Oversold arms the setup. Entry waits for a later cross back above the entry level."""

from india.backtesting.strategies.base import stop_target_fields, Strategy
from india.scanner.indicators import rsi


def recovery_action(rsi_values, oversold, entry, exit_level, in_position):
    """Last-bar action. A reading that is only oversold does not enter."""
    armed = False
    action = None
    for index in range(1, len(rsi_values)):
        current = rsi_values[index]
        previous = rsi_values[index - 1]
        if current is None or previous is None:
            continue
        if current < oversold:
            armed = True
            continue
        if armed and previous <= entry and current > entry:
            armed = False
            if index == len(rsi_values) - 1 and not in_position:
                action = "enter"
        if in_position and previous <= exit_level and current > exit_level and index == len(rsi_values) - 1:
            action = "exit"
    return action


class RsiRecoveryStrategy(Strategy):
    name = "rsi"

    def warmup_bars(self, config):
        return int(config.get("period", 14)) + 1

    def on_bar(self, ctx):
        config = ctx["config"]
        closes = [bar.close for bar in ctx["bars"]]
        period = int(config.get("period", 14))
        values = rsi(closes, period)
        action = recovery_action(
            values,
            float(config.get("oversold", 30)),
            float(config.get("entry", 30)),
            float(config.get("exit", 70)),
            bool(ctx.get("position_open")),
        )
        if action is None:
            return []
        fields = stop_target_fields(config)
        if action == "enter":
            fields.update({"action": "enter_long", "reason": "rsi_recovery"})
        else:
            fields.update({"action": "exit", "reason": "rsi_exit"})
        return [fields]
