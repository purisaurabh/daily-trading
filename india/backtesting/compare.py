"""Run several strategies on the same candles and separate books."""

import copy

from india.backtesting.runner import make_portfolio, run_frames, strategy_settings
from india.config import enforce_paper


def compare_strategies(frames, names, base_configs, interval, style, start, end, quality,
                       module_config, capital=None, allow_incomplete=False, risk=None):
    """Each name gets a new strategy object and a new portfolio. Books are not shared."""
    module_config = enforce_paper(module_config)
    results = []
    for name in names:
        settings = strategy_settings(name, base_configs.get(name))
        portfolio = make_portfolio(module_config, capital=capital, risk_overrides=risk)
        result = run_frames(
            frames, name, settings, portfolio, interval, style, start, end,
            copy.deepcopy(quality), allow_incomplete,
        )
        result["strategy"] = name
        results.append(result)
    overall = all(item["complete"] for item in results) if results else False
    return {"complete": overall, "results": results, "paper": True, "live_trading": False, "order_sent": False}
