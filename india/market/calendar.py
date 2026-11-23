"""Asia/Kolkata cash-market calendar for 2026.

IST is UTC+05:30 all year. This module uses a fixed offset and does not
apply daylight-saving rules. Regular hours are 09:15-15:30. A special
session keeps the hours published for that session. Risk-policy offsets
(opening range, no new entry, flat by) are applied to that session's own
close, not to the regular 09:15 open.
"""

import datetime as dt
import json
import os

IST = dt.timezone(dt.timedelta(hours=5, minutes=30), name="Asia/Kolkata")
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CALENDAR = os.path.join(HERE, "holidays_2026.json")


class CalendarError(ValueError):
    pass


def ensure_ist(moment):
    """Return an aware datetime in Asia/Kolkata. Naive values are rejected."""
    if not isinstance(moment, dt.datetime):
        raise CalendarError("expected a datetime")
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        raise CalendarError("timestamp must be timezone-aware (Asia/Kolkata)")
    return moment.astimezone(IST)


def clock(moment):
    """IST wall time without a tzinfo, so it compares with session times."""
    return ensure_ist(moment).time().replace(tzinfo=None)


def parse_hhmm(text):
    hour, minute = text.split(":")
    return dt.time(int(hour), int(minute))


def _shift(wall, minutes):
    base = dt.datetime.combine(dt.date(2000, 1, 1), wall)
    moved = base + dt.timedelta(minutes=minutes)
    if moved.date() != base.date():
        raise CalendarError("session policy crossed midnight")
    return moved.time()


def load_calendar(path=None):
    path = path or DEFAULT_CALENDAR
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("timezone") != "Asia/Kolkata" or data.get("utc_offset") != "+05:30":
        raise CalendarError("calendar timezone must be Asia/Kolkata (+05:30)")
    if data.get("dst") is not False:
        raise CalendarError("this calendar does not use daylight saving")
    return data


class Session(object):
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def as_dict(self):
        out = {}
        for key, value in self.__dict__.items():
            if isinstance(value, dt.time):
                out[key] = value.strftime("%H:%M")
            elif isinstance(value, dt.date):
                out[key] = value.isoformat()
            else:
                out[key] = value
        return out

    def is_continuous_at(self, moment):
        if self.kind == "closed" or self.open is None:
            return False
        moment = ensure_ist(moment)
        if moment.date() != self.date:
            return False
        wall = clock(moment)
        return self.open <= wall < self.close

    def entry_decision(self, moment, style):
        moment = ensure_ist(moment)
        if style not in ("intraday", "swing"):
            return False, "style must be intraday or swing"
        if self.kind == "closed":
            return False, "market is closed (%s)" % (self.name or "closed")
        if moment.date() != self.date:
            return False, "timestamp is not on this session date"
        wall = clock(moment)
        if wall < self.open or wall >= self.close:
            return False, "outside the continuous session %s-%s" % (
                self.open.strftime("%H:%M"), self.close.strftime("%H:%M"))
        if style == "intraday" and wall >= self.no_new_entry:
            return False, "no new intraday entry at or after %s" % self.no_new_entry.strftime("%H:%M")
        return True, "entry allowed"

    def flatten_due(self, moment, style):
        """Intraday positions are due to be flat at this session's flat-by time."""
        if style != "intraday" or self.kind == "closed":
            return False
        moment = ensure_ist(moment)
        if moment.date() != self.date:
            return False
        return clock(moment) >= self.flat_by


def _policy_session(day, kind, name, start_text, end_text, source, notes, regular, extra):
    start = parse_hhmm(start_text)
    end = parse_hhmm(end_text)
    if start >= end:
        raise CalendarError("session %s ends at or before it opens" % day.isoformat())
    opening_end = _shift(start, int(regular["opening_range_minutes"]))
    if opening_end > end:
        opening_end = end
    no_new = _shift(end, -int(regular["no_new_entry_minutes_before_close"]))
    flat_by = _shift(end, -int(regular["flat_by_minutes_before_close"]))
    if no_new < start:
        no_new = start
    if flat_by < start:
        flat_by = start
    return Session(
        date=day,
        kind=kind,
        name=name,
        open=start,
        close=end,
        opening_range_start=start,
        opening_range_end=opening_end,
        no_new_entry=no_new,
        flat_by=flat_by,
        source=source,
        notes=notes,
        regular_open_was_not_used=kind != "regular",
        **extra
    )


def _index(rows, key="date"):
    return {row[key]: row for row in rows}


def session_on(day, cas=False, data=None, extra_special=None):
    """Session for a calendar date.

    cas=True uses cas_continuous_end on a special session when the circular
    gives one. Regular sessions have one close for the whole cash market.
    """
    if isinstance(day, dt.datetime):
        day = ensure_ist(day).date()
    elif isinstance(day, str):
        day = dt.date.fromisoformat(day)
    data = data or load_calendar()
    regular = data["regular_session"]
    holidays = _index(data.get("holidays") or [])
    specials = list(data.get("special_sessions") or [])
    if extra_special:
        specials.extend(extra_special)
    special = None
    for row in specials:
        if row["date"] == day.isoformat():
            if special is not None:
                raise CalendarError("two special sessions on %s" % day.isoformat())
            special = row
    holiday = holidays.get(day.isoformat())
    if holiday and special:
        raise CalendarError(
            "%s is both a holiday and a special session; refusing to guess the hours"
            % day.isoformat()
        )
    if special:
        end_text = special["continuous_end"]
        end_note = special.get("notes", "")
        if cas and special.get("cas_continuous_end"):
            end_text = special["cas_continuous_end"]
            end_note = (end_note + " CAS continuous end is %s." % end_text).strip()
        return _policy_session(
            day,
            special.get("kind") or "special",
            special.get("name") or "special session",
            special["continuous_start"],
            end_text,
            special.get("source", ""),
            end_note,
            regular,
            {
                "cas": bool(cas),
                "preopen_start": special.get("preopen_start"),
                "preopen_end": special.get("preopen_end"),
            },
        )
    if holiday or day.weekday() >= 5:
        name = holiday["name"] if holiday else ("Saturday" if day.weekday() == 5 else "Sunday")
        source = holiday.get("source", "") if holiday else ""
        return Session(
            date=day,
            kind="closed",
            name=name,
            open=None,
            close=None,
            opening_range_start=None,
            opening_range_end=None,
            no_new_entry=None,
            flat_by=None,
            source=source,
            notes="closed",
            regular_open_was_not_used=False,
            cas=bool(cas),
            preopen_start=None,
            preopen_end=None,
        )
    return _policy_session(
        day,
        "regular",
        "regular cash session",
        regular["open"],
        regular["close"],
        "regular session in holidays_2026.json",
        regular.get("hours_note", ""),
        regular,
        {"cas": bool(cas), "preopen_start": None, "preopen_end": None},
    )


def previous_trading_day(day, data=None):
    if isinstance(day, dt.datetime):
        day = ensure_ist(day).date()
    elif isinstance(day, str):
        day = dt.date.fromisoformat(day)
    cursor = day - dt.timedelta(days=1)
    for _ in range(20):
        found = session_on(cursor, data=data)
        if found.kind != "closed":
            return cursor
        cursor -= dt.timedelta(days=1)
    raise CalendarError("no trading day within 20 days before %s" % day.isoformat())


def status(moment, cas=False, data=None):
    moment = ensure_ist(moment)
    sess = session_on(moment.date(), cas=cas, data=data)
    return {
        "timezone": "Asia/Kolkata",
        "utc_offset": "+05:30",
        "now": moment.isoformat(),
        "open": sess.is_continuous_at(moment),
        "session": sess.as_dict(),
    }


def _print_status(argv):
    import argparse
    parser = argparse.ArgumentParser(description="NSE/BSE cash calendar (Asia/Kolkata).")
    parser.add_argument("--now", help="ISO timestamp. Naive values are rejected.")
    parser.add_argument("--date", help="YYYY-MM-DD session lookup")
    parser.add_argument("--cas", action="store_true", help="use the CAS continuous end on a special session")
    args = parser.parse_args(argv)
    if args.date:
        sess = session_on(args.date, cas=args.cas)
        print(json.dumps(sess.as_dict(), indent=2))
        return 0
    if args.now:
        moment = dt.datetime.fromisoformat(args.now)
    else:
        moment = dt.datetime.now(IST)
    print(json.dumps(status(moment, cas=args.cas), indent=2))
    return 0


def main(argv=None):
    return _print_status(argv)


if __name__ == "__main__":
    raise SystemExit(main())
