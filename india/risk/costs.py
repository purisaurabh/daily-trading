"""Paper brokerage, statutory-style charges, and slippage.

Every rate comes from the config the caller passes. Defaults in config.json
are editable assumptions, not a broker tariff and not tax advice.
Amounts are quantized to one paisa (0.01 INR), half up.
"""

from decimal import Decimal, ROUND_HALF_UP

PAISE = Decimal("0.01")


def inr(value):
    if isinstance(value, Decimal):
        amount = value
    else:
        amount = Decimal(str(value))
    return amount.quantize(PAISE, rounding=ROUND_HALF_UP)


def _pct(turnover, rate):
    return inr(Decimal(str(turnover)) * Decimal(str(rate)) / Decimal("100"))


def slipped_price(quote, side, slippage_bps):
    """Buy fills higher. Sell fills lower. Zero bps leaves the quote unchanged."""
    quote = Decimal(str(quote))
    factor = Decimal(str(slippage_bps)) / Decimal("10000")
    if side == "buy":
        return inr(quote * (Decimal("1") + factor))
    if side == "sell":
        return inr(quote * (Decimal("1") - factor))
    raise ValueError("side must be buy or sell")


def breakdown(side, qty, price, style, schedule):
    """Cost of one fill. `price` is the fill price, after slippage if any."""
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    if style not in ("intraday", "swing"):
        raise ValueError("style must be intraday or swing")
    qty = int(qty)
    price = inr(price)
    turnover = inr(price * qty)
    variable = _pct(turnover, schedule.get("brokerage_pct", 0))
    flat = inr(schedule.get("brokerage_inr_per_order", 0))
    brokerage = variable if variable > flat else flat
    cap = schedule.get("brokerage_cap_inr")
    if cap is not None:
        brokerage = min(brokerage, inr(cap))
    if style == "intraday":
        stt_rate = schedule.get("stt_intraday_sell_pct", 0) if side == "sell" else 0
        stamp_rate = schedule.get("stamp_intraday_buy_pct", 0) if side == "buy" else 0
    else:
        stt_rate = schedule.get("stt_delivery_pct", 0)
        stamp_rate = schedule.get("stamp_delivery_buy_pct", 0) if side == "buy" else 0
    stt = _pct(turnover, stt_rate)
    exchange = _pct(turnover, schedule.get("exchange_txn_pct", 0))
    sebi = _pct(turnover, schedule.get("sebi_pct", 0))
    stamp = _pct(turnover, stamp_rate)
    gst_base = brokerage + exchange + sebi
    gst = _pct(gst_base, schedule.get("gst_pct_on_brokerage_exchange_sebi", 0))
    total = brokerage + stt + exchange + sebi + stamp + gst
    return {
        "side": side,
        "style": style,
        "qty": qty,
        "price": price,
        "turnover": turnover,
        "brokerage": brokerage,
        "stt": stt,
        "exchange": exchange,
        "sebi": sebi,
        "stamp": stamp,
        "gst": gst,
        "total": total,
    }


def as_strings(costs):
    out = {}
    for key, value in costs.items():
        if isinstance(value, Decimal):
            out[key] = format(value, "f")
        else:
            out[key] = value
    return out
