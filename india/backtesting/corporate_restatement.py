"""Stage 6 C.3 / C.3.1. Portfolio restatement using Stage 4 corporate-action factors.

Does not re-implement Stage 4 factor formulas. Callers supply the resolved
price_factor and volume_factor (rational text or Fraction) from Stage 4.

C.3.1 keeps restated absolute prices as exact fractions.Fraction values.
Cash settlement and raw market OHLC stay on the existing Decimal/paisa path.
"""

from decimal import Decimal
from fractions import Fraction

from india.data.actions import decimal_rational, rational_text
from india.risk.costs import inr

FRACTIONAL_SHARE_DEFECT = "fractional_share_holding"
PENDING_INVALIDATED_DEFECT = "corporate_action_pending_invalidated"
CORRECTION_REBASE_DEFECT = "corporate_action_correction_rebases_position"
CONFLICTING_ACTION_ID_DEFECT = "conflicting_corporate_action_id"

ABSOLUTE_STOP_MODES = frozenset({"price", "range_low", "range_mid"})
ABSOLUTE_TARGET_MODES = frozenset({"price"})
RELATIVE_STOP_MODES = frozenset({"pct", "points"})
RELATIVE_TARGET_MODES = frozenset({"rr", "pct"})


def as_fraction(value):
    if isinstance(value, Fraction):
        return value
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, bool):
        raise TypeError("boolean is not a price")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(Decimal(str(value)))
    parsed = decimal_rational(value)
    if parsed is not None:
        return parsed
    text = str(value).strip()
    return Fraction(text)


def market_fraction(value):
    """Exact Fraction of a raw market price. Does not paisa-round."""
    return as_fraction(value)


def fraction_to_inr(value):
    """Presentation / fill-settlement boundary only. Not for authoritative storage."""
    number = as_fraction(value)
    return inr(Decimal(number.numerator) / Decimal(number.denominator))


def execution_level_quote(level):
    """Paisa execution quote from a stop/target level at fill time only."""
    if isinstance(level, Fraction):
        return fraction_to_inr(level)
    return inr(level)


def money_text(value):
    """Serialize a money/price field for reports without inventing float."""
    if isinstance(value, Fraction):
        as_decimal = Decimal(value.numerator) / Decimal(value.denominator)
        quantized = inr(as_decimal)
        if Fraction(quantized) == value:
            return format(quantized, "f")
        return rational_text(value)
    if isinstance(value, Decimal):
        return format(inr(value), "f")
    if isinstance(value, str):
        return value
    return format(inr(value), "f")


def exact_pnl_text(value):
    """Serialize exact P&L (may be sub-paisa rational) for trade records."""
    number = as_fraction(value)
    as_decimal = Decimal(number.numerator) / Decimal(number.denominator)
    quantized = inr(as_decimal)
    if Fraction(quantized) == number:
        return format(quantized, "f")
    return rational_text(number)


def compound_factors(action_docs):
    """Compound Stage 4 price/volume factors from visible action documents."""
    price = Fraction(1)
    volume = Fraction(1)
    action_ids = []
    for action in action_docs or []:
        pf = as_fraction(action.get("price_factor"))
        vf = as_fraction(action.get("volume_factor"))
        price *= pf
        volume *= vf
        if action.get("action_id"):
            action_ids.append(action["action_id"])
    return {
        "price_factor": price,
        "volume_factor": volume,
        "price_factor_text": rational_text(price),
        "volume_factor_text": rational_text(volume),
        "action_ids": sorted(set(action_ids)),
    }


def restate_position_fields(position, price_factor, volume_factor):
    """Return updated position fields, or an error dict for fractional shares.

    Cash is not touched. No trade/fill/P&L is created. Quantity must land on a
    positive whole share; otherwise the caller must halt the simulation.
    Absolute prices stay as exact Fraction values (C.3.1).
    """
    price = as_fraction(price_factor)
    volume = as_fraction(volume_factor)
    old_qty = Fraction(int(position["qty"]))
    new_qty = old_qty * volume
    if new_qty.denominator != 1 or new_qty <= 0:
        return None, {
            "kind": FRACTIONAL_SHARE_DEFECT,
            "defect_type": FRACTIONAL_SHARE_DEFECT,
            "severity": "blocking",
            "detail": (
                "Corporate-action volume factor %s turns quantity %s into %s; "
                "whole-share holdings only; no rounding and no cash-in-lieu."
                % (rational_text(volume), str(old_qty), rational_text(new_qty))
            ),
        }
    updates = {
        "qty": int(new_qty),
        "entry_fill": as_fraction(position["entry_fill"]) * price,
        "entry_quote": as_fraction(position["entry_quote"]) * price,
        "stop": as_fraction(position["stop"]) * price,
        "target": as_fraction(position["target"]) * price,
    }
    if position.get("actual_risk") is not None:
        updates["actual_risk"] = as_fraction(position["actual_risk"]) * price
    if position.get("actual_reward") is not None:
        updates["actual_reward"] = as_fraction(position["actual_reward"]) * price
    # Exact notional conservation: q' * entry' == q0 * E0
    if updates["entry_fill"] * updates["qty"] != as_fraction(position["entry_fill"]) * old_qty:
        return None, {
            "kind": FRACTIONAL_SHARE_DEFECT,
            "defect_type": FRACTIONAL_SHARE_DEFECT,
            "severity": "blocking",
            "detail": (
                "Restatement failed exact notional conservation for quantity %s and "
                "price factor %s." % (str(old_qty), rational_text(price))
            ),
        }
    return updates, None


def apply_position_restatement(position, updates):
    """Mutate position in place with restated fields. Identity keys stay put."""
    for key, value in updates.items():
        position[key] = value
    return position


def restate_pending_plan(plan, price_factor):
    """Restate or leave a pending plan. Returns (status, plan_or_none, defect_or_none).

    status: 'ok' | 'invalidate' | 'unchanged'
    Relative entry modes are left alone (resolve on the raw fill bar).
    Absolute resolved prices are scaled by the Stage 4 price factor and kept as Fraction.
    Pending exits rely on restated position stop/target; the plan itself is unchanged.
    """
    if plan is None:
        return "unchanged", plan, None
    action = plan.get("action")
    price = as_fraction(price_factor)
    if action == "exit":
        # Ordinary exits use restated position stop/target. An embedded absolute
        # quote must be scaled; an unusable absolute quote is invalidated.
        if "absolute_price" not in plan:
            return "unchanged", plan, None
        try:
            updated = dict(plan)
            updated["absolute_price"] = as_fraction(plan["absolute_price"]) * price
            return "ok", updated, None
        except (TypeError, ValueError, ZeroDivisionError):
            return "invalidate", None, _pending_defect(
                "Absolute pending exit quote could not be restated with price factor %s."
                % rational_text(price)
            )
    if action != "enter_long":
        return "invalidate", None, _pending_defect(
            "Pending action %s cannot be restated across a corporate action." % action
        )
    signal = dict(plan.get("signal") or {})
    if not signal:
        return "invalidate", None, _pending_defect(
            "Pending entry has no signal payload to restate or re-resolve."
        )
    stop_mode = signal.get("stop_mode")
    target_mode = signal.get("target_mode")
    changed = False
    if stop_mode in ABSOLUTE_STOP_MODES:
        try:
            signal["stop_value"] = as_fraction(signal["stop_value"]) * price
        except (TypeError, ValueError, ZeroDivisionError):
            return "invalidate", None, _pending_defect(
                "Absolute pending stop could not be restated with price factor %s."
                % rational_text(price)
            )
        changed = True
    elif stop_mode not in RELATIVE_STOP_MODES:
        return "invalidate", None, _pending_defect(
            "Pending stop_mode %s is not safe to carry across a corporate action."
            % (stop_mode,)
        )
    if target_mode in ABSOLUTE_TARGET_MODES:
        try:
            signal["target_value"] = as_fraction(signal["target_value"]) * price
        except (TypeError, ValueError, ZeroDivisionError):
            return "invalidate", None, _pending_defect(
                "Absolute pending target could not be restated with price factor %s."
                % rational_text(price)
            )
        changed = True
    elif target_mode not in RELATIVE_TARGET_MODES:
        return "invalidate", None, _pending_defect(
            "Pending target_mode %s is not safe to carry across a corporate action."
            % (target_mode,)
        )
    if not changed:
        return "unchanged", plan, None
    updated = dict(plan)
    updated["signal"] = signal
    return "ok", updated, None


def _pending_defect(detail):
    return {
        "kind": PENDING_INVALIDATED_DEFECT,
        "defect_type": PENDING_INVALIDATED_DEFECT,
        "severity": "blocking",
        "detail": detail,
        "explanation": detail,
    }


def rebase_defect(symbol, exchange, interval, session_date, detail):
    return {
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "session_date": session_date,
        "kind": CORRECTION_REBASE_DEFECT,
        "defect_type": CORRECTION_REBASE_DEFECT,
        "timestamp": None,
        "original_epoch": None,
        "detail": detail,
        "explanation": detail,
        "null_fields": [],
        "severity": "blocking",
        "source": "corporate_action",
    }


def records_canonically_equal(left, right):
    """True when two Stage 4 action rows are economically/identity identical."""
    keys = (
        "action_id", "event_id", "corrects_action_id", "symbol", "exchange",
        "method", "ex_date", "effective_date", "known_from", "known_at",
        "price_factor", "volume_factor", "terms_json", "source",
        "methodology_version",
    )
    for key in keys:
        if left.get(key) != right.get(key):
            return False
    # terms may be dict on one side
    left_terms = left.get("terms")
    right_terms = right.get("terms")
    if left_terms is not None or right_terms is not None:
        if left_terms != right_terms:
            return False
    return True
