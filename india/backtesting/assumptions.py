"""Execution assumptions stored with every backtest report."""

DISCLAIMER = (
    "Backtesting results are simulations based on historical data and assumptions. "
    "Profitable historical performance does not guarantee future returns. "
    "Validate data completeness, transaction costs, execution assumptions, and "
    "out-of-sample performance before treating a result as evidence."
)

ASSUMPTIONS = [
    "Signals are computed after a candle closes and can use only that candle and earlier candles.",
    "A market entry or a signalled exit fills at the next candle's open, then slippage. The signal candle's close is never the fill.",
    "If that next candle does not exist, the order is unfilled and no price is invented.",
    "Buy slippage raises the fill. Sell slippage lowers the fill. Slippage is applied once per fill and is not subtracted again from gross P&L.",
    "Stop and target are accepted only against the slippage-adjusted entry fill. Actual risk and reward:risk use that fill.",
    "Percent and point stops are measured from the fill. A reward-multiple target is placed from the fill.",
    "A stop at or above the fill, a target at or below the fill, or a reward:risk ratio below the minimum rejects the order.",
    "Buy-side slippage is not applied a second time when the fill is already known.",
    "Entry charges are computed once and stored. Exit charges are computed once and stored. Cash moves by those stored totals.",
    "Gross P&L is (exit fill - entry fill) * quantity, after slippage and before brokerage and statutory charges.",
    "Net P&L subtracts the stored entry and exit charges from gross P&L.",
    "When a candle's low touches the stop and its high touches the target, the stop is filled. The reason is stop_and_target_same_bar_stop_first.",
    "A gap through the stop sells at the open. A gap through the target sells at the target, so the extra gap is not credited.",
    "After an entry at the open, that same candle can still reach the stop or the target. The entry is booked first.",
    "Intraday square-off is signalled at the close of the last candle that closes at or before flat-by and fills at the next candle's open when that open is still inside the session.",
    "If no candle opens in the flat-by window, the square-off is unfilled, the position stays open, and complete is false.",
    "Open positions are marked at the last completed close. They are not copied into the closed-trade list. No hypothetical exit charge is applied to the mark.",
    "Daily Yahoo timestamps are 00:00 UTC, which is 05:30 IST on the session date. The session date is that IST date. The clock is not required to be 09:15.",
    "A daily fill price is the daily candle's open. The reported execution clock is that session's published open, because that is when the open price exists. The Yahoo timestamp is stored beside it.",
    "Missing candles, null OHLC, duplicate timestamps, and invalid OHLC stay in the data-quality report. They are not filled.",
    "A null OHLC candle keeps its original Yahoo timestamp and is reported as null_ohlcv. It is not rewritten as an ordinary missing candle.",
    "Weekends, holidays, and gaps around the published Muhurat session are expected breaks.",
    "There is no leverage, no margin, and no short selling. Quantities are whole shares.",
    "Costs come from the Indian module config. They are assumptions, not a broker tariff and not tax advice.",
]
