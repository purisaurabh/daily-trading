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
    "Store-backed historical_pit loads raw candles from HistoryStore. The default provider is synthetic when omitted. Providers with storage_permitted=false, including Yahoo, are rejected. Offline JSON and Yahoo are not used as fallbacks when HistoryStore is selected.",
    "Store-backed historical_pit uses rolling point-in-time Stage 4 adjusted lookback for strategy indicators (corporate-actions-v1-split-bonus). Fills, stops, targets, marks, and equity use raw market prices (adjusted_lookback_raw_execution_v1). Adjusted candles are never written to HistoryStore.",
    "When a corporate action is provably visible before ex-open and a position or pending order crosses ex-open, C.3 restates quantity and absolute prices with Stage 4 price/volume factors before that session's fills, stops, targets, or strategy decisions. Cash is unchanged; no corporate-action trade or P&L is invented.",
    "C.3.1 restates every eligible book at one timestamp with plan->validate->apply atomicity. Restated absolute prices stay exact fractions.Fraction values; raw OHLC and cash settlement stay Decimal/paisa. Corporate actions are discovered via security_id listing aliases, then resolved once through Stage 4.",
    "If a corporate action first becomes visible on or after its ex-date while a position or pending order that crossed the ex-date open remains, the affected book freezes with corporate_action_visibility_after_ex_date and complete=false. Flat books without pending orders are not stopped solely for late visibility. known_from == ex_date does not prove pre-open knowledge.",
    "When Stage 4 blocks the rolling adjusted view (for example competing_corrections), C.2.2 freezes the affected book, never substitutes raw bars as an adjusted strategy prefix, never labels raw bars as adjusted_lookback, propagates the original Stage 4 blocking finding into data_quality, and marks complete=false even if the book is flat. allow_incomplete does not make that run complete.",
    "C.3.1.1 requires a 1:1 aligned adjusted strategy prefix for every raw-prefix timestamp. Empty, partial, missing, duplicate, or misaligned adjusted history freezes only the affected book before fills, stops, targets, or strategy; raw candles are never inserted into an adjusted_lookback prefix.",
    "If a Stage 4 volume factor would produce a fractional share holding, C.3 stops the entire simulation with fractional_share_holding, preserves the last valid portfolio snapshot, and does not round or create cash-in-lieu. A later correction that changes factors after restatement stops with corporate_action_correction_rebases_position.",
    "C.4.1 attaches a versioned reproducibility manifest to each run result with separate configuration, assumptions, and input_manifest hashes. Run id and creation time are excluded from input_manifest_hash. Manifests are snapshots; later HistoryStore appends do not rewrite them.",
    "C.4.2 writes that manifest atomically to reproducibility.json beside the existing run reports and prints the input_manifest_hash and file path on the CLI. Summary.json keeps only hash references, not a duplicate full manifest.",
    "Events are sorted by candle timestamp, then by book_key. At one timestamp, fills, stops, targets, and strategy scheduling run sequentially in that book_key order. When shared cash or max_open_positions is exhausted by an earlier book, a later book is rejected (for example max_open_positions or insufficient_cash). Identical inputs therefore produce the same winner; this is deterministic contention, not simultaneous reservation or fair allocation.",
    "Index membership removal blocks new entries (not_index_member) for that session. An already-open position is not liquidated solely because membership ended; it may still exit through a strategy exit, stop, target, square-off, or max-holding rule while listing and price series remain. A missing listing or missing price can still mark the run incomplete. Delisting and suspension status observations are informational for listing identity and do not by themselves end index membership or guarantee that a security remains tradable.",
    "A candle with valid OHLC and volume exactly zero remains a usable bar under candle validation (negative volume is invalid). Zero volume alone does not block a paper fill, change fill pricing, slippage, or risk rules, and does not invent volume. Stage 3 HistoryStore quality may emit a zero_volume_run warning for consecutive zero-volume candles while keeping complete=true. Allowing zero-volume bars is a backtesting policy for research continuity; it is not evidence of realistic executable liquidity.",
]
