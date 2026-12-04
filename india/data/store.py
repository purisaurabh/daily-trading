"""SQLite catalog and content-addressed raw files.

A fetch is stored only when its provider capability has storage_permitted
true. Raw files are written by a temp file and an atomic replace. Recovery
reports raw files that never received a committed catalog row. It does not
delete them.

Normalized candles can be rebuilt from the raw files. Every normalized
point is also kept as an append-only observation. A later usable value may
fill a null or invalid candle. It does not replace a candle that is already
valid. Corporate-action and membership rows are a ledger. The store identity
hashes the whole store. A dataset hash is a snapshot of one date window.
"""

import datetime as dt
import json
import os
import sqlite3
import uuid

from india.backtesting.data import DataError, assert_calendar_covers, parse_date
from india.data.actions import (
    METHODOLOGY as ADJUSTMENT_METHODOLOGY,
    _known_at_problem,
    _known_at_value,
    adjusted_document,
    bonus_factors,
    build_view,
    content_hash,
    rational_text,
    split_factors,
)
from india.data.coverage import session_coverage
from india.data.normalize import (
    canonical_bytes,
    load_defaults,
    normalize_points,
    raw_document,
    sha256_bytes,
    values_equal,
)
from india.data.provider import FetchRequest, StorageNotPermitted
from india.data.quality import assess_series, calendar_version, candle_usable, warning_thresholds
from india.market.calendar import IST, CalendarError, ensure_ist, session_on
from india.market.symbols import SymbolError, normalize_exchange

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fetches (
    fetch_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    storage_permitted INTEGER NOT NULL,
    retention_restrictions TEXT NOT NULL,
    redistribution_restrictions TEXT NOT NULL,
    source_terms TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    interval TEXT NOT NULL,
    requested_start TEXT NOT NULL,
    requested_end TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    raw_sha256 TEXT,
    raw_relpath TEXT,
    status TEXT NOT NULL,
    error TEXT,
    price_basis TEXT,
    limitations TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    normalizer_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candles (
    candle_id INTEGER PRIMARY KEY,
    fetch_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    interval TEXT NOT NULL,
    ts_original TEXT NOT NULL,
    ts_ist TEXT NOT NULL,
    session_date TEXT NOT NULL,
    open TEXT,
    high TEXT,
    low TEXT,
    close TEXT,
    volume TEXT,
    null_fields TEXT NOT NULL,
    price_basis TEXT NOT NULL,
    UNIQUE (provider, symbol, exchange, interval, ts_ist),
    FOREIGN KEY (fetch_id) REFERENCES fetches(fetch_id)
);
CREATE TABLE IF NOT EXISTS candle_observations (
    observation_id INTEGER PRIMARY KEY,
    fetch_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    interval TEXT NOT NULL,
    ts_original TEXT NOT NULL,
    ts_ist TEXT NOT NULL,
    session_date TEXT NOT NULL,
    open TEXT,
    high TEXT,
    low TEXT,
    close TEXT,
    volume TEXT,
    null_fields TEXT NOT NULL,
    price_basis TEXT NOT NULL,
    usable INTEGER NOT NULL,
    FOREIGN KEY (fetch_id) REFERENCES fetches(fetch_id)
);
CREATE TABLE IF NOT EXISTS conflicts (
    conflict_id INTEGER PRIMARY KEY,
    existing_fetch_id TEXT NOT NULL,
    new_fetch_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    interval TEXT NOT NULL,
    session_date TEXT,
    ts_ist TEXT NOT NULL,
    existing_values TEXT NOT NULL,
    new_values TEXT NOT NULL,
    resolution TEXT NOT NULL DEFAULT 'unresolved'
);
CREATE TABLE IF NOT EXISTS corporate_actions (
    action_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    effective_date TEXT NOT NULL,
    known_from TEXT NOT NULL,
    method TEXT NOT NULL,
    price_factor TEXT,
    volume_factor TEXT,
    source TEXT NOT NULL,
    methodology_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS corporate_action_details (
    action_id TEXT PRIMARY KEY,
    event_id TEXT,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    method TEXT NOT NULL,
    terms_json TEXT NOT NULL,
    ex_date TEXT NOT NULL,
    known_at TEXT,
    source TEXT NOT NULL,
    corrects_action_id TEXT,
    price_factor TEXT,
    volume_factor TEXT,
    methodology_version TEXT NOT NULL,
    FOREIGN KEY (action_id) REFERENCES corporate_actions(action_id)
);
CREATE TABLE IF NOT EXISTS membership_records (
    membership_id TEXT PRIMARY KEY,
    index_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    source TEXT NOT NULL,
    confidence TEXT NOT NULL,
    membership_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS security_observations (
    observation_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    security_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    symbol TEXT,
    exchange TEXT,
    isin TEXT,
    successor_security_id TEXT,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    known_from TEXT NOT NULL,
    known_at TEXT,
    source TEXT NOT NULL,
    corrects_observation_id TEXT,
    CHECK (kind IN (
        'listing', 'rename', 'delisting', 'suspension', 'resumption',
        'exchange_change', 'merger', 'isin'
    )),
    CHECK (exchange IS NULL OR exchange IN ('NSE', 'BSE')),
    CHECK (effective_to IS NULL OR effective_to > effective_from)
);
CREATE TABLE IF NOT EXISTS membership_observations (
    observation_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    index_id TEXT NOT NULL,
    security_id TEXT,
    published_symbol TEXT,
    published_exchange TEXT,
    record_kind TEXT NOT NULL,
    effective_from TEXT,
    effective_to TEXT,
    coverage_from TEXT,
    coverage_to TEXT,
    known_from TEXT NOT NULL,
    known_at TEXT,
    source TEXT NOT NULL,
    corrects_observation_id TEXT,
    CHECK (record_kind IN ('spell', 'coverage')),
    CHECK (published_exchange IS NULL OR published_exchange IN ('NSE', 'BSE')),
    CHECK (
        (record_kind = 'spell'
            AND security_id IS NOT NULL
            AND published_symbol IS NOT NULL
            AND published_exchange IS NOT NULL
            AND effective_from IS NOT NULL
            AND coverage_from IS NULL
            AND coverage_to IS NULL
            AND (effective_to IS NULL OR effective_to > effective_from))
        OR
        (record_kind = 'coverage'
            AND security_id IS NULL
            AND published_symbol IS NULL
            AND published_exchange IS NULL
            AND effective_from IS NULL
            AND effective_to IS NULL
            AND coverage_from IS NOT NULL
            AND coverage_to IS NOT NULL
            AND coverage_to > coverage_from)
    )
);
CREATE TABLE IF NOT EXISTS datasets (
    dataset_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    identity_json TEXT NOT NULL,
    complete INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dataset_findings (
    dataset_id TEXT NOT NULL,
    severity TEXT NOT NULL,
    finding_json TEXT NOT NULL
);
"""


class StoreError(RuntimeError):
    pass


class HistoryStore(object):
    def __init__(self, root):
        self.root = root
        self.raw_dir = os.path.join(root, "raw")
        os.makedirs(self.raw_dir, exist_ok=True)
        self.db_path = os.path.join(root, "history.sqlite")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.isolation_level = None
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        defaults = load_defaults()
        self.conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
            (defaults["schema_version"],),
        )

    def close(self):
        self.conn.close()

    def put(self, result, inject=None):
        """Store one fetch. inject is a test hook: 'before-replace' or 'after-replace'."""
        self._require_storage(result)
        assert_calendar_covers(result.request.start, result.request.end)
        defaults = load_defaults()
        body = canonical_bytes(raw_document(
            result, defaults["schema_version"], defaults["normalizer_version"],
        ))
        digest = sha256_bytes(body)
        final_path = os.path.join(self.raw_dir, digest + ".json")
        temp_path = None
        replaced = False
        if not os.path.exists(final_path):
            temp_path = self._write_temp(body, digest)
        fetch_id = uuid.uuid4().hex
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if inject == "before-replace":
                raise StoreError("injected failure before replace")
            if temp_path is not None:
                os.replace(temp_path, final_path)
                replaced = True
                temp_path = None
            if inject == "after-replace":
                raise StoreError("injected failure after replace")
            status, _counts = self._insert_fetch(
                fetch_id, result, digest, digest + ".json", defaults,
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            if temp_path and os.path.exists(temp_path) and not replaced:
                os.remove(temp_path)
            raise
        return {"fetch_id": fetch_id, "status": status, "raw_sha256": digest, "raw_path": final_path}

    def update(self, provider, symbol, exchange, interval, start, end):
        """Fetch sessions that are not fully covered. One provider, no fallback."""
        capability = getattr(provider, "capability", None)
        self._require_capability(capability)
        repairs = self.plan_repairs(capability.provider, symbol, exchange, interval, start, end)
        fetch_ids = []
        statuses = []
        for repair in repairs:
            request = FetchRequest(
                symbol, exchange, interval, repair["start"], repair["end"],
                timestamps=repair["timestamps"] or None,
            )
            result = provider.fetch(request)
            if result.capability.provider != capability.provider or result.capability.storage_permitted is not True:
                raise StorageNotPermitted(
                    "update refused a provider switch or a source without storage permission"
                )
            outcome = self.put(result)
            fetch_ids.append(outcome["fetch_id"])
            statuses.append(outcome["status"])
        return {
            "provider": capability.provider,
            "fetched": len(fetch_ids),
            "gaps": [
                {
                    "start": repair["start"].isoformat(),
                    "end": repair["end"].isoformat(),
                    "timestamps": list(repair["timestamps"]),
                }
                for repair in repairs
            ],
            "fetch_ids": fetch_ids,
            "statuses": statuses,
        }

    def plan_gaps(self, provider, symbol, exchange, interval, start, end):
        """Date ranges still missing a complete session. Weekends stay inside one range."""
        return [(item["start"], item["end"]) for item in self.plan_repairs(
            provider, symbol, exchange, interval, start, end,
        )]

    def plan_repairs(self, provider, symbol, exchange, interval, start, end):
        """Incomplete sessions, with the intraday timestamps that are still unusable."""
        sessions = self.coverage(provider, symbol, exchange, interval, start, end)
        incomplete = [item for item in sessions if item["status"] != "complete"]
        if not incomplete:
            return []
        grouped = []
        current = None
        for item in incomplete:
            day = parse_date(item["session_date"])
            stamps = [] if interval == "1d" else list(item["missing"])
            if current is None:
                current = [day, day, stamps]
                continue
            if _only_closed_between(current[1], day):
                current[1] = day
                current[2].extend(stamps)
                continue
            grouped.append(current)
            current = [day, day, stamps]
        grouped.append(current)
        return [
            {"start": start_day, "end": end_day, "timestamps": tuple(sorted(set(stamps)))}
            for start_day, end_day, stamps in grouped
        ]

    def coverage(self, provider, symbol, exchange, interval, start, end):
        start = parse_date(start)
        end = parse_date(end)
        symbol = symbol.upper()
        exchange = exchange.upper()
        candles = self._candles_for(provider, symbol, exchange, interval, start, end)
        fetches = self._fetches_for(provider, symbol, exchange, interval)
        return session_coverage(interval, start, end, candles, fetches)

    def report_orphans(self):
        """List raw files with no committed fetch. Does not delete anything."""
        referenced = set()
        for row in self.conn.execute("SELECT raw_sha256 FROM fetches WHERE raw_sha256 IS NOT NULL"):
            referenced.add(row["raw_sha256"])
        orphans = []
        temps = []
        for name in sorted(os.listdir(self.raw_dir)):
            path = os.path.join(self.raw_dir, name)
            if not os.path.isfile(path):
                continue
            info = {"path": path, "bytes": os.path.getsize(path)}
            if name.startswith(".tmp-"):
                temps.append(info)
                continue
            sha = name[:-5] if name.endswith(".json") else name
            info["sha256"] = sha
            if sha not in referenced:
                orphans.append(info)
        return {"orphans": orphans, "uncommitted_temp_files": temps}

    def report_missing_raw(self):
        """Catalog rows whose raw file is absent. Rows are left in place."""
        missing = []
        for row in self.conn.execute("SELECT fetch_id, raw_sha256, raw_relpath FROM fetches"):
            if not row["raw_relpath"]:
                continue
            path = os.path.join(self.raw_dir, row["raw_relpath"])
            if not os.path.exists(path):
                missing.append({
                    "fetch_id": row["fetch_id"],
                    "raw_sha256": row["raw_sha256"],
                    "path": path,
                })
        return missing

    def add_membership_record(self, record):
        """Append a membership ledger row. Candles are not changed."""
        defaults = load_defaults()
        fields = _require_fields(record, (
            "index_name", "symbol", "exchange", "effective_from", "source", "confidence",
        ))
        membership_id = record.get("membership_id") or uuid.uuid4().hex
        self.conn.execute(
            """INSERT INTO membership_records (
                membership_id, index_name, symbol, exchange, effective_from, effective_to,
                source, confidence, membership_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                membership_id, fields["index_name"], fields["symbol"].upper(),
                fields["exchange"].upper(), fields["effective_from"], record.get("effective_to"),
                fields["source"], fields["confidence"], defaults["membership_version"],
            ),
        )
        return membership_id

    def add_security_observation(self, record):
        """Append one security observation. Existing rows are not updated."""
        row = _security_observation_row(record)
        self._insert_observation_row("security_observations", row, _SECURITY_OBSERVATION_COLUMNS)
        return row["observation_id"]

    def add_membership_observation(self, record):
        """Append one spell or coverage observation. Existing rows are not updated."""
        row = _membership_observation_row(record)
        self._insert_observation_row("membership_observations", row, _MEMBERSHIP_OBSERVATION_COLUMNS)
        return row["observation_id"]

    def _insert_observation_row(self, table, row, columns):
        if row["corrects_observation_id"]:
            self._require_correction_target(table, row)
        placeholders = ", ".join("?" for _ in columns)
        names = ", ".join(columns)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT INTO %s (%s) VALUES (%s)" % (table, names, placeholders),
                tuple(row[name] for name in columns),
            )
            self.conn.execute("COMMIT")
        except sqlite3.IntegrityError as exc:
            self.conn.execute("ROLLBACK")
            if "observation_id" in str(exc):
                raise StoreError("observation %s is already stored" % row["observation_id"])
            raise StoreError("observation %s was rejected by a store constraint" % row["observation_id"])
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def _require_correction_target(self, table, row):
        target_id = row["corrects_observation_id"]
        if target_id == row["observation_id"]:
            raise StoreError("observation %s cannot correct itself" % row["observation_id"])
        found = self.conn.execute(
            "SELECT * FROM %s WHERE observation_id = ?" % table,
            (target_id,),
        ).fetchone()
        if found is None:
            raise StoreError(
                "correction %s does not reference a stored %s row" % (row["observation_id"], table)
            )
        target = dict(found)
        if target["event_id"] != row["event_id"]:
            raise StoreError(
                "correction %s must share event_id with %s" % (row["observation_id"], target_id)
            )
        if table == "security_observations":
            if target["security_id"] != row["security_id"] or target["kind"] != row["kind"]:
                raise StoreError(
                    "correction %s does not match the security and kind of %s"
                    % (row["observation_id"], target_id)
                )
        else:
            if target["index_id"] != row["index_id"] or target["record_kind"] != row["record_kind"]:
                raise StoreError(
                    "correction %s does not match the index and record kind of %s"
                    % (row["observation_id"], target_id)
                )
            if row["record_kind"] == "spell" and target["security_id"] != row["security_id"]:
                raise StoreError(
                    "correction %s does not match the security of %s" % (row["observation_id"], target_id)
                )
        self._reject_correction_cycle(table, row["observation_id"], target_id)

    def _reject_correction_cycle(self, table, observation_id, target_id):
        """Walk corrects_observation_id edges. A cycle or a path back to this id is rejected."""
        seen = set()
        current = target_id
        while current is not None:
            if current == observation_id:
                raise StoreError(
                    "correction %s would create a cycle through %s" % (observation_id, target_id)
                )
            if current in seen:
                raise StoreError(
                    "correction %s references a cyclic chain at %s" % (observation_id, current)
                )
            seen.add(current)
            found = self.conn.execute(
                "SELECT corrects_observation_id FROM %s WHERE observation_id = ?" % table,
                (current,),
            ).fetchone()
            if found is None:
                return
            current = found["corrects_observation_id"]

    def add_corporate_action_record(self, record):
        """Append an event. Factors are stored and are not applied to candles."""
        defaults = load_defaults()
        fields = _require_fields(record, (
            "symbol", "exchange", "effective_date", "known_from", "method", "source",
        ))
        action_id = record.get("action_id") or uuid.uuid4().hex
        self.conn.execute(
            """INSERT INTO corporate_actions (
                action_id, symbol, exchange, effective_date, known_from, method,
                price_factor, volume_factor, source, methodology_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                action_id, fields["symbol"].upper(), fields["exchange"].upper(),
                fields["effective_date"], fields["known_from"], fields["method"],
                _optional_text(record.get("price_factor")),
                _optional_text(record.get("volume_factor")),
                fields["source"], defaults["corporate_action_methodology_version"],
            ),
        )
        return action_id

    def add_adjustment_action(self, record):
        """Append a split or bonus detail. Candles, observations, and raw files stay unchanged."""
        action_id = record.get("action_id") or uuid.uuid4().hex
        symbol = (record.get("symbol") or "").upper()
        exchange = (record.get("exchange") or "").upper()
        method = (record.get("method") or "").strip()
        ex_date = record.get("ex_date") or record.get("effective_date")
        terms = _adjustment_terms(record)
        computed = split_factors(terms.get("old_shares"), terms.get("new_shares")) if method == "split" else None
        if method == "bonus":
            computed = bonus_factors(terms.get("old_shares"), terms.get("bonus_shares"))
        price_text = _optional_text(record.get("price_factor"))
        volume_text = _optional_text(record.get("volume_factor"))
        if price_text is None and computed is not None:
            price_text = rational_text(computed[0])
        if volume_text is None and computed is not None:
            volume_text = rational_text(computed[1])
        known_at = record.get("known_at")
        if isinstance(known_at, dt.datetime):
            known_at = known_at.isoformat()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.add_corporate_action_record({
                "action_id": action_id,
                "symbol": symbol,
                "exchange": exchange,
                "effective_date": ex_date,
                "known_from": record.get("known_from"),
                "method": method,
                "source": record.get("source"),
                "price_factor": price_text,
                "volume_factor": volume_text,
            })
            self.conn.execute(
                """INSERT INTO corporate_action_details (
                    action_id, event_id, symbol, exchange, method, terms_json, ex_date,
                    known_at, source, corrects_action_id, price_factor, volume_factor,
                    methodology_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    action_id, _optional_text(record.get("event_id")), symbol, exchange, method,
                    json.dumps(terms, sort_keys=True, separators=(",", ":")),
                    ex_date, known_at, record.get("source"),
                    _optional_text(record.get("corrects_action_id")),
                    price_text, volume_text, ADJUSTMENT_METHODOLOGY,
                ),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return action_id

    def membership_as_of(self, session_date, index_name=None, symbol=None, exchange=None):
        """Members knowable on session_date. effective_to is exclusive."""
        session_date = parse_date(session_date).isoformat()
        clauses = ["effective_from <= ?", "(effective_to IS NULL OR effective_to > ?)"]
        args = [session_date, session_date]
        if index_name:
            clauses.append("index_name = ?")
            args.append(index_name)
        if symbol:
            clauses.append("symbol = ?")
            args.append(symbol.upper())
        if exchange:
            clauses.append("exchange = ?")
            args.append(exchange.upper())
        sql = "SELECT * FROM membership_records WHERE " + " AND ".join(clauses) + " ORDER BY symbol"
        return [dict(row) for row in self.conn.execute(sql, args)]

    def corporate_actions_as_of(self, symbol, exchange, session_date):
        """Events whose known_from and effective_date are on or before session_date."""
        session_date = parse_date(session_date).isoformat()
        rows = self.conn.execute(
            """SELECT * FROM corporate_actions
               WHERE symbol = ? AND exchange = ? AND known_from <= ? AND effective_date <= ?
               ORDER BY effective_date, action_id""",
            (symbol.upper(), exchange.upper(), session_date, session_date),
        )
        return [dict(row) for row in rows]

    def rebuild_from_raw(self):
        """Replace normalized candles and conflicts from raw files. Raw files stay."""
        fetches = [dict(row) for row in self.conn.execute(
            "SELECT * FROM fetches ORDER BY retrieved_at, fetch_id"
        )]
        loaded = []
        for fetch in fetches:
            path = os.path.join(self.raw_dir, fetch["raw_relpath"])
            if not os.path.exists(path):
                raise StoreError("raw file missing for fetch %s; nothing was deleted" % fetch["fetch_id"])
            with open(path, "rb") as handle:
                body = handle.read()
            if sha256_bytes(body) != fetch["raw_sha256"]:
                raise StoreError("raw file hash mismatch for fetch %s; nothing was deleted" % fetch["fetch_id"])
            loaded.append((fetch, json.loads(body.decode("utf-8"))))
        replay = _replay(loaded)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DELETE FROM candles")
            self.conn.execute("DELETE FROM conflicts")
            self.conn.execute("DELETE FROM candle_observations")
            for candle in replay["candles"]:
                self._insert_candle(candle)
            for conflict in replay["conflicts"]:
                self._insert_conflict(conflict)
            for observation in replay["observations"]:
                self._insert_observation(observation)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return {
            "candles": len(replay["candles"]),
            "conflicts": len(replay["conflicts"]),
            "observations": len(replay["observations"]),
        }

    def build_dataset(self, dataset_id, series, start, end, adjustments_required=False,
                      created_at=None, warning_rules=None,
                      membership_as_of=None, membership_visibility_mode=None):
        """Hash one date window.

        The requested price window is independent of membership_as_of. When no
        membership cutoff is supplied, Stage 5 v1 membership observations stay
        out of the hash. requested_end is never used as that cutoff.
        """
        start = parse_date(start)
        end = parse_date(end)
        assert_calendar_covers(start, end)
        self.rebuild_from_raw()
        defaults = load_defaults()
        rules = warning_thresholds(defaults, warning_rules)
        created_at = created_at or "1970-01-01T00:00:00+05:30"
        all_defects = []
        all_warnings = []
        all_information = []
        candles = []
        observations = []
        provenance = []
        bases = []
        symbols = []
        for spec in series:
            provider = spec.get("provider") or "synthetic"
            symbol = spec["symbol"].upper()
            exchange = spec["exchange"].upper()
            interval = spec["interval"]
            symbols.append((symbol, exchange))
            fetched = [
                row for row in self._fetches_for(provider, symbol, exchange, interval)
                if _fetch_intersects(row, start, end)
            ]
            group_candles = self._candles_for(provider, symbol, exchange, interval, start, end)
            conflicts = [
                row for row in self._conflicts_for(provider, symbol, exchange, interval)
                if row.get("session_date") and start.isoformat() <= row["session_date"] <= end.isoformat()
            ]
            normalizer_defects = []
            limitations = []
            for fetch in fetched:
                document = self._read_raw(fetch)
                _points, defects = normalize_points(
                    document.get("points") or [], symbol, exchange, interval,
                    fetch["price_basis"] or "", provider,
                )
                normalizer_defects.extend(defects)
                normalizer_defects.extend(_same_file_duplicates(document.get("points") or [], fetch, provider))
                limitations.extend(json.loads(fetch["limitations"] or "[]"))
                provenance.append(_provenance_from_row(fetch))
                if fetch["price_basis"]:
                    bases.append(fetch["price_basis"])
            quality = assess_series(
                symbol, exchange, interval, group_candles, start, end, provider,
                conflicts=conflicts,
                corporate_actions=self._snapshot_actions([(symbol, exchange)], end),
                provider_limitations=limitations,
                normalizer_defects=normalizer_defects,
                adjustments_required=adjustments_required,
                warning_rules=rules,
            )
            all_defects.extend(quality["defects"])
            all_warnings.extend(quality["warnings"])
            all_information.extend(quality["information"])
            candles.extend(_public_candle(row) for row in group_candles)
            observations.extend(self._observations_between(provider, symbol, exchange, interval, start, end))
        membership_docs, membership_defects, cutoff_text, cutoff_mode = _dataset_membership_observations(
            self._membership_observation_ledger(), symbols, start, end,
            membership_as_of, membership_visibility_mode,
        )
        all_defects.extend(membership_defects)
        identity = {
            "schema_version": defaults["schema_version"],
            "normalizer_version": defaults["normalizer_version"],
            "calendar_version": calendar_version(),
            "corporate_action_methodology_version": defaults["corporate_action_methodology_version"],
            "corporate_action_ledger": self._snapshot_actions(symbols, end),
            "membership_version": defaults["membership_version"],
            "membership_ledger": self._snapshot_membership(symbols, start, end),
            "membership_observations": membership_docs,
            "membership_as_of": cutoff_text,
            "membership_visibility_mode": cutoff_mode,
            "price_basis": sorted(set(bases)),
            "provenance": sorted(provenance, key=lambda row: row["fetch_id"]),
            "candles": sorted(candles, key=_candle_sort_key),
            "observations": sorted(observations, key=_observation_sort_key),
            "defects": _sort_findings(all_defects),
            "warnings": _sort_findings(all_warnings),
            "information": _sort_findings(all_information),
            "quality_rules": {
                "zero_volume_run": rules["zero_volume_run"],
                "discontinuity_pct": rules["discontinuity_pct"],
            },
            "adjustments_required": bool(adjustments_required),
            "requested_start": start.isoformat(),
            "requested_end": end.isoformat(),
            "series": sorted(
                (
                    {
                        "provider": spec.get("provider") or "synthetic",
                        "symbol": spec["symbol"].upper(),
                        "exchange": spec["exchange"].upper(),
                        "interval": spec["interval"],
                    }
                    for spec in series
                ),
                key=lambda row: (row["provider"], row["symbol"], row["exchange"], row["interval"]),
            ),
            "as_of_rule": (
                "This snapshot includes candles, observations, fetches, conflicts, and quality "
                "findings whose session or request intersects the requested dates. Corporate "
                "actions are included when known_from and effective_date are on or before the "
                "snapshot end. Legacy membership_records are included when their interval "
                "overlaps the snapshot. Stage 5 membership_observations are included only when "
                "an explicit membership_as_of cutoff is supplied, the published listing matches "
                "the series, the effective interval overlaps the requested window, and the row "
                "is visible under membership_visibility_mode. requested_end is never that cutoff. "
                "This is not a training-period snapshot."
            ),
        }
        encoded = canonical_bytes(identity)
        digest = sha256_bytes(encoded)
        text = encoded.decode("utf-8")
        complete = not all_defects
        previous = self.conn.execute(
            "SELECT version, content_hash FROM datasets WHERE dataset_id = ?",
            (dataset_id,),
        ).fetchone()
        if previous is not None and previous["content_hash"] == digest:
            version = previous["version"]
        else:
            version = 1 if previous is None else int(previous["version"]) + 1
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.execute("DELETE FROM dataset_findings WHERE dataset_id = ?", (dataset_id,))
                self.conn.execute(
                    """INSERT OR REPLACE INTO datasets (
                        dataset_id, version, content_hash, identity_json, complete, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)""",
                    (dataset_id, version, digest, text, 1 if complete else 0, created_at),
                )
                for severity, rows in (
                    ("blocking", all_defects),
                    ("warning", all_warnings),
                    ("information", all_information),
                ):
                    for item in rows:
                        self.conn.execute(
                            "INSERT INTO dataset_findings (dataset_id, severity, finding_json) VALUES (?, ?, ?)",
                            (dataset_id, severity, json.dumps(item, sort_keys=True)),
                        )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return {
            "dataset_id": dataset_id,
            "version": version,
            "content_hash": digest,
            "complete": complete,
            "defects": all_defects,
            "warnings": all_warnings,
            "information": all_information,
            "identity": identity,
        }

    def build_adjusted_dataset(self, dataset_id, symbol, exchange, interval, start, end, as_of, mode,
                               lookback_start=None, provider="synthetic", warning_rules=None):
        """Build a derived adjusted view. Accepted candles and raw files are not written."""
        start = parse_date(start)
        end = parse_date(end)
        assert_calendar_covers(start, end)
        if lookback_start:
            assert_calendar_covers(parse_date(lookback_start), end)
        self.rebuild_from_raw()
        symbol = symbol.upper()
        exchange = exchange.upper()
        floor = parse_date(lookback_start or start)
        candles = self._candles_for(provider, symbol, exchange, interval, floor, end)
        records = self._adjustment_records(symbol, exchange)
        view = build_view(
            candles, records, mode, as_of, interval, start, end, symbol, exchange, lookback_start,
        )
        defaults = load_defaults()
        rules = warning_thresholds(defaults, warning_rules)
        normalizer_defects, defect_fetches = self._normalization_findings(
            provider, symbol, exchange, interval, floor, end,
        )
        stored_conflicts = self._conflicts_for(provider, symbol, exchange, interval)
        quality = _adjusted_quality(
            view, candles, symbol, exchange, interval, provider, start, end, lookback_start,
            stored_conflicts, normalizer_defects, rules,
        )
        included = set(view["eligible_timestamps"])
        observations = [
            row for row in self._observations_between(
                provider, symbol, exchange, interval, floor, end,
            )
            if row["ts_ist"] in included
        ]
        included_candles = view["raw_candles"] + view["lookback_raw_candles"]
        fetch_ids = {row.get("fetch_id") for row in included_candles}
        fetch_ids.update(row.get("fetch_id") for row in observations)
        fetch_ids.update(defect_fetches)
        provenance = sorted(
            (
                _provenance_from_row(row)
                for row in self._fetches_for(provider, symbol, exchange, interval)
                if row["fetch_id"] in fetch_ids
            ),
            key=lambda row: row["fetch_id"],
        )
        observations = sorted(observations, key=_observation_sort_key)
        bases = [row.get("price_basis") for row in included_candles if row.get("price_basis")]
        document, complete, adjusted, lookback_adjusted = adjusted_document(
            view, quality, provenance, observations, bases,
            {
                "schema_version": defaults["schema_version"],
                "normalizer_version": defaults["normalizer_version"],
                "calendar_version": calendar_version(),
            },
            symbol, exchange, interval, provider, start, end, lookback_start,
            rules,
            _relevant_action_records(records, view),
            _relevant_conflicts(stored_conflicts, view, start, end, lookback_start),
        )
        return {
            "dataset_id": dataset_id,
            "complete": complete,
            "adjusted": adjusted,
            "lookback_adjusted": lookback_adjusted,
            "content_hash": content_hash(document),
            "defects": document["defects"],
            "warnings": document["warnings"],
            "information": document["information"],
            "eligible_timestamps": view["eligible_timestamps"],
            "point_in_time": view["point_in_time"],
            "identity": document,
        }

    def store_identity(self):
        """Hash the whole store. Unrelated rows are included here and not in a snapshot."""
        defaults = load_defaults()
        document = {
            "schema_version": defaults["schema_version"],
            "normalizer_version": defaults["normalizer_version"],
            "calendar_version": calendar_version(),
            "corporate_action_methodology_version": defaults["corporate_action_methodology_version"],
            "membership_version": defaults["membership_version"],
            "fetches": sorted(
                (_provenance_from_row(row) for row in self.list_fetches()),
                key=lambda row: row["fetch_id"],
            ),
            "observations": sorted(
                (
                    _public_observation(row)
                    for row in self.conn.execute(
                        "SELECT * FROM candle_observations ORDER BY observation_id"
                    )
                ),
                key=_observation_sort_key,
            ),
            "candles": sorted(
                (_public_candle(row) for row in self.conn.execute("SELECT * FROM candles")),
                key=_candle_sort_key,
            ),
            "conflicts": sorted(
                (_public_conflict(row) for row in self.conn.execute("SELECT * FROM conflicts")),
                key=_conflict_sort_key,
            ),
            "corporate_actions": sorted(self._action_ledger(), key=lambda row: row["action_id"]),
            "membership": sorted(self._membership_ledger(), key=lambda row: row["membership_id"]),
            "security_observations": sorted(
                (_public_security_observation(row) for row in self._security_observation_ledger()),
                key=lambda row: row["observation_id"],
            ),
            "membership_observations": sorted(
                (_public_membership_observation(row) for row in self._membership_observation_ledger()),
                key=lambda row: row["observation_id"],
            ),
            "datasets": sorted(
                (_public_dataset(row) for row in self.conn.execute(
                    "SELECT * FROM datasets ORDER BY dataset_id"
                )),
                key=lambda row: row["dataset_id"],
            ),
            "dataset_findings": sorted(
                (_public_dataset_finding(row) for row in self.conn.execute(
                    "SELECT * FROM dataset_findings ORDER BY dataset_id, severity, finding_json"
                )),
                key=lambda row: (
                    row["dataset_id"], row["severity"],
                    json.dumps(row["finding"], sort_keys=True),
                ),
            ),
        }
        return {
            "store_hash": sha256_bytes(canonical_bytes(document)),
            "document": document,
        }

    def dataset_row(self, dataset_id):
        row = self.conn.execute(
            "SELECT * FROM datasets WHERE dataset_id = ?", (dataset_id,)
        ).fetchone()
        return None if row is None else dict(row)

    def list_fetches(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM fetches ORDER BY retrieved_at, fetch_id"
        )]

    def candle_count(self):
        return self.conn.execute("SELECT COUNT(*) AS n FROM candles").fetchone()["n"]

    def candles_for(self, symbol, interval):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM candles WHERE symbol = ? AND interval = ? ORDER BY ts_ist",
            (symbol.upper(), interval),
        )]

    def candles_between(self, provider, symbol, exchange, interval, start, end):
        """Public read-only window of stored raw candles for one listing series.

        Reuses _candles_for retrieval semantics. Does not rebuild, adjust, write,
        or synthesize candles. Returns public candle dicts ordered by ts_ist.
        """
        from india.backtesting.data import parse_date
        from india.market.symbols import normalize_exchange

        start = parse_date(start)
        end = parse_date(end)
        provider = (provider or "").strip()
        symbol = (symbol or "").strip().upper()
        exchange = normalize_exchange(exchange)
        interval = (interval or "").strip()
        rows = self._candles_for(provider, symbol, exchange, interval, start, end)
        return [_public_candle(row) for row in rows]

    def adjustment_records(self, symbol, exchange):
        """Public read-only Stage 4 split/bonus records for one listing.

        Does not apply adjustments, rebuild candles, or write to the store.
        """
        from india.market.symbols import normalize_exchange

        symbol = (symbol or "").strip().upper()
        exchange = normalize_exchange(exchange)
        return self._adjustment_records(symbol, exchange)

    def observations_for(self, symbol, interval):
        return [
            _public_observation(row)
            for row in self.conn.execute(
                """SELECT * FROM candle_observations
                   WHERE symbol = ? AND interval = ?
                   ORDER BY observation_id""",
                (symbol.upper(), interval),
            )
        ]

    def _require_storage(self, result):
        self._require_capability(result.capability)

    def _require_capability(self, capability):
        if capability is None or capability.storage_permitted is not True:
            provider = None if capability is None else capability.provider
            raise StorageNotPermitted(
                "permanent storage is not permitted for provider %s" % (provider or "unknown")
            )

    def _write_temp(self, body, digest):
        name = ".tmp-%s-%s" % (digest[:16], uuid.uuid4().hex)
        path = os.path.join(self.raw_dir, name)
        with open(path, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        return path

    def _insert_fetch(self, fetch_id, result, digest, relpath, defaults):
        candles, defects = normalize_points(
            result.points, result.request.symbol, result.request.exchange,
            result.request.interval, result.price_basis, result.capability.provider,
        )
        self.conn.execute(
            """INSERT INTO fetches (
                fetch_id, provider, storage_permitted, retention_restrictions,
                redistribution_restrictions, source_terms, symbol, exchange, interval,
                requested_start, requested_end, retrieved_at, raw_sha256, raw_relpath,
                status, error, price_basis, limitations, schema_version, normalizer_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                fetch_id, result.capability.provider, 1,
                result.capability.retention_restrictions,
                result.capability.redistribution_restrictions,
                result.capability.source_terms,
                result.request.symbol, result.request.exchange, result.request.interval,
                result.request.start.isoformat(), result.request.end.isoformat(),
                result.retrieved_at.isoformat(), digest, relpath, "pending", result.error,
                result.price_basis, json.dumps(list(result.limitations)),
                defaults["schema_version"], defaults["normalizer_version"],
            ),
        )
        inserted = matched = conflicts = 0
        if result.status == "ok":
            for candle in candles:
                incoming = dict(candle)
                incoming["fetch_id"] = fetch_id
                incoming["provider"] = result.capability.provider
                self._insert_observation(incoming)
                outcome = self._merge_candle(fetch_id, result.capability.provider, candle)
                if outcome in ("inserted", "repaired"):
                    inserted += 1
                elif outcome == "duplicate":
                    matched += 1
                else:
                    conflicts += 1
        if result.status == "error":
            status = "error"
        elif conflicts:
            status = "conflict"
        elif inserted == 0 and matched:
            status = "duplicate"
        elif result.status == "ok" and not result.points:
            status = "empty"
        else:
            status = "stored"
        self.conn.execute(
            "UPDATE fetches SET status = ? WHERE fetch_id = ?",
            (status, fetch_id),
        )
        return status, {"inserted": inserted, "matched": matched, "conflicts": conflicts, "defects": defects}

    def _merge_candle(self, fetch_id, provider, candle):
        existing = self.conn.execute(
            """SELECT * FROM candles
               WHERE provider = ? AND symbol = ? AND exchange = ? AND interval = ? AND ts_ist = ?""",
            (provider, candle["symbol"], candle["exchange"], candle["interval"], candle["ts_ist"]),
        ).fetchone()
        incoming = dict(candle)
        incoming["fetch_id"] = fetch_id
        incoming["provider"] = provider
        decision = _accept_decision(
            None if existing is None else _public_candle(existing),
            _public_candle(incoming),
        )
        if decision == "insert":
            self._insert_candle(incoming)
            return "inserted"
        if decision == "duplicate":
            return "duplicate"
        if decision == "repair":
            self._update_candle(incoming)
            return "repaired"
        self._insert_conflict({
            "existing_fetch_id": existing["fetch_id"],
            "new_fetch_id": fetch_id,
            "provider": provider,
            "symbol": candle["symbol"],
            "exchange": candle["exchange"],
            "interval": candle["interval"],
            "session_date": candle["session_date"],
            "ts_ist": candle["ts_ist"],
            "existing_values": _value_blob(existing),
            "new_values": _value_blob(incoming),
            "resolution": "unresolved",
        })
        return "conflict"

    def _insert_candle(self, candle):
        self.conn.execute(
            """INSERT INTO candles (
                fetch_id, provider, symbol, exchange, interval, ts_original, ts_ist,
                session_date, open, high, low, close, volume, null_fields, price_basis
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                candle["fetch_id"], candle["provider"], candle["symbol"], candle["exchange"],
                candle["interval"], candle["ts_original"], candle["ts_ist"], candle["session_date"],
                candle.get("open"), candle.get("high"), candle.get("low"), candle.get("close"),
                candle.get("volume"), json.dumps(list(candle.get("null_fields") or [])),
                candle["price_basis"],
            ),
        )

    def _update_candle(self, candle):
        """Replace a null or invalid accepted candle. A valid candle never takes this path."""
        self.conn.execute(
            """UPDATE candles
               SET fetch_id = ?, ts_original = ?, open = ?, high = ?, low = ?, close = ?,
                   volume = ?, null_fields = ?, price_basis = ?
               WHERE provider = ? AND symbol = ? AND exchange = ? AND interval = ? AND ts_ist = ?""",
            (
                candle["fetch_id"], candle["ts_original"],
                candle.get("open"), candle.get("high"), candle.get("low"), candle.get("close"),
                candle.get("volume"), json.dumps(list(candle.get("null_fields") or [])),
                candle["price_basis"],
                candle["provider"], candle["symbol"], candle["exchange"], candle["interval"],
                candle["ts_ist"],
            ),
        )

    def _insert_observation(self, candle):
        self.conn.execute(
            """INSERT INTO candle_observations (
                fetch_id, provider, symbol, exchange, interval, ts_original, ts_ist,
                session_date, open, high, low, close, volume, null_fields, price_basis, usable
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                candle["fetch_id"], candle["provider"], candle["symbol"], candle["exchange"],
                candle["interval"], candle["ts_original"], candle["ts_ist"], candle["session_date"],
                candle.get("open"), candle.get("high"), candle.get("low"), candle.get("close"),
                candle.get("volume"), json.dumps(list(candle.get("null_fields") or [])),
                candle["price_basis"], 1 if candle_usable(candle) else 0,
            ),
        )

    def _insert_conflict(self, conflict):
        self.conn.execute(
            """INSERT INTO conflicts (
                existing_fetch_id, new_fetch_id, provider, symbol, exchange, interval,
                session_date, ts_ist, existing_values, new_values, resolution
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                conflict["existing_fetch_id"], conflict["new_fetch_id"], conflict["provider"],
                conflict["symbol"], conflict["exchange"], conflict["interval"],
                conflict.get("session_date"), conflict["ts_ist"],
                conflict["existing_values"], conflict["new_values"],
                conflict.get("resolution") or "unresolved",
            ),
        )

    def _fetches_for(self, provider, symbol, exchange, interval):
        return [dict(row) for row in self.conn.execute(
            """SELECT * FROM fetches
               WHERE provider = ? AND symbol = ? AND exchange = ? AND interval = ?
               ORDER BY retrieved_at, fetch_id""",
            (provider, symbol, exchange, interval),
        )]

    def _candles_for(self, provider, symbol, exchange, interval, start, end):
        rows = []
        for row in self.conn.execute(
            """SELECT * FROM candles
               WHERE provider = ? AND symbol = ? AND exchange = ? AND interval = ?
               ORDER BY ts_ist""",
            (provider, symbol, exchange, interval),
        ):
            if start.isoformat() <= row["session_date"] <= end.isoformat():
                item = dict(row)
                item["null_fields"] = json.loads(item["null_fields"])
                rows.append(item)
        return rows

    def _conflicts_for(self, provider, symbol, exchange, interval):
        return [dict(row) for row in self.conn.execute(
            """SELECT * FROM conflicts
               WHERE provider = ? AND symbol = ? AND exchange = ? AND interval = ?""",
            (provider, symbol, exchange, interval),
        )]

    def _observations_between(self, provider, symbol, exchange, interval, start, end):
        rows = []
        for row in self.conn.execute(
            """SELECT * FROM candle_observations
               WHERE provider = ? AND symbol = ? AND exchange = ? AND interval = ?
               ORDER BY ts_ist, fetch_id, observation_id""",
            (provider, symbol, exchange, interval),
        ):
            if start.isoformat() <= row["session_date"] <= end.isoformat():
                rows.append(_public_observation(row))
        return rows

    def _snapshot_actions(self, symbols, end):
        end_text = end.isoformat()
        rows = []
        for symbol, exchange in sorted(set(symbols)):
            for row in self._actions_for(symbol, exchange):
                if row["known_from"] <= end_text and row["effective_date"] <= end_text:
                    rows.append(dict(row))
        rows.sort(key=lambda row: row["action_id"])
        return rows

    def _snapshot_membership(self, symbols, start, end):
        start_text = start.isoformat()
        end_text = end.isoformat()
        wanted = set(symbols)
        rows = []
        for row in self._membership_ledger():
            if (row["symbol"], row["exchange"]) not in wanted:
                continue
            if row["effective_from"] > end_text:
                continue
            if row["effective_to"] and row["effective_to"] <= start_text:
                continue
            rows.append(dict(row))
        rows.sort(key=lambda row: row["membership_id"])
        return rows

    def _actions_for(self, symbol, exchange):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM corporate_actions WHERE symbol = ? AND exchange = ? ORDER BY effective_date",
            (symbol, exchange),
        )]

    def _adjustment_records(self, symbol, exchange):
        details = {
            row["action_id"]: dict(row)
            for row in self.conn.execute(
                "SELECT * FROM corporate_action_details WHERE symbol = ? AND exchange = ?",
                (symbol, exchange),
            )
        }
        records = []
        for row in self._actions_for(symbol, exchange):
            detail = details.get(row["action_id"], {})
            terms = json.loads(detail["terms_json"]) if detail.get("terms_json") else {}
            records.append({
                "action_id": row["action_id"],
                "event_id": detail.get("event_id"),
                "symbol": row["symbol"],
                "exchange": row["exchange"],
                "method": row["method"],
                "terms": terms,
                "ex_date": detail.get("ex_date") or row["effective_date"],
                "effective_date": row["effective_date"],
                "known_from": row["known_from"],
                "known_at": detail.get("known_at"),
                "source": detail.get("source") or row["source"],
                "corrects_action_id": detail.get("corrects_action_id"),
                "supplied_price_factor": row.get("price_factor"),
                "supplied_volume_factor": row.get("volume_factor"),
            })
        return records

    def _action_ledger(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM corporate_actions ORDER BY action_id"
        )]

    def _membership_ledger(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM membership_records ORDER BY membership_id"
        )]

    def security_observations(self, security_id=None):
        rows = self._security_observation_ledger()
        if security_id is None:
            return rows
        return [row for row in rows if row["security_id"] == security_id]

    def membership_observations(self, index_id=None):
        rows = self._membership_observation_ledger()
        if index_id is None:
            return rows
        return [row for row in rows if row["index_id"] == index_id]

    def _security_observation_ledger(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM security_observations ORDER BY observation_id"
        )]

    def _membership_observation_ledger(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM membership_observations ORDER BY observation_id"
        )]

    def _read_raw(self, fetch):
        path = os.path.join(self.raw_dir, fetch["raw_relpath"])
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    def _normalization_findings(self, provider, symbol, exchange, interval, start, end):
        """Re-read raw points the way the unadjusted builder does.

        A malformed timestamp never becomes a candle, so it is kept from the
        raw file. A dated finding outside this window stays out.
        """
        findings = []
        fetch_ids = set()
        for fetch in self._fetches_for(provider, symbol, exchange, interval):
            if not _fetch_intersects(fetch, start, end):
                continue
            document = self._read_raw(fetch)
            points = document.get("points") or []
            _candles, defects = normalize_points(
                points, symbol, exchange, interval, fetch["price_basis"] or "", provider,
            )
            defects.extend(_same_file_duplicates(points, fetch, provider))
            kept = []
            for item in defects:
                session = item.get("session_date")
                if session and not (start.isoformat() <= session <= end.isoformat()):
                    continue
                kept.append(item)
            if kept:
                findings.extend(kept)
                fetch_ids.add(fetch["fetch_id"])
        return findings, fetch_ids


def _adjustment_terms(record):
    terms = {}
    for name in ("old_shares", "new_shares", "bonus_shares"):
        if name in record and record[name] is not None:
            value = record[name]
            terms[name] = value.strip() if isinstance(value, str) else str(value)
    return terms


def _adjusted_quality(view, candles, symbol, exchange, interval, provider, start, end,
                      lookback_start, conflicts, normalizer_defects, warning_rules):
    carried = list(normalizer_defects or [])
    if not view.get("as_of_date"):
        return _findings_from(carried)
    try:
        from india.backtesting.data import DataError, interval_seconds
        interval_seconds(interval)
    except DataError:
        return _findings_from(carried)
    as_of_date = parse_date(view["as_of_date"])
    floor = parse_date(lookback_start) if lookback_start else start
    if view["point_in_time"] == "timestamp" and interval == "1d":
        simulated = dt.datetime.fromisoformat(view["as_of"])
        quality_end = _last_completed_session(floor, min(end, as_of_date), simulated)
        asof = simulated
    elif view["point_in_time"] == "timestamp":
        quality_end = min(end, as_of_date)
        asof = dt.datetime.fromisoformat(view["as_of"])
    else:
        quality_end = min(end, as_of_date)
        session = session_on(as_of_date)
        if session.close is None:
            asof = dt.datetime.combine(as_of_date, dt.time(23, 59), IST)
        else:
            asof = dt.datetime.combine(as_of_date, session.close, IST)
    if quality_end is None or quality_end < floor:
        return _findings_from(carried)
    included = set(view["eligible_timestamps"])
    chosen = []
    for candle in candles:
        opened = candle.get("ts_ist")
        if opened in included and floor.isoformat() <= candle["session_date"] <= quality_end.isoformat():
            chosen.append(candle)
    visible_actions = []
    for row in view.get("visible_actions") or []:
        visible_actions.append({
            "symbol": symbol,
            "exchange": exchange,
            "effective_date": row.get("ex_date"),
            "known_from": row.get("known_from"),
            "method": row.get("method"),
            "source": row.get("source"),
        })
    window_conflicts = [
        row for row in conflicts
        if row.get("session_date") and floor.isoformat() <= row["session_date"] <= quality_end.isoformat()
    ]
    return assess_series(
        symbol, exchange, interval, chosen, floor, quality_end, provider,
        conflicts=window_conflicts,
        corporate_actions=visible_actions,
        normalizer_defects=carried,
        asof=asof,
        warning_rules=warning_rules,
    )


def _findings_from(defects):
    blocking = [row for row in defects if row.get("severity") == "blocking"]
    warnings = [row for row in defects if row.get("severity") == "warning"]
    information = [
        row for row in defects if row.get("severity") not in ("blocking", "warning")
    ]
    return {"defects": blocking, "warnings": warnings, "information": information}


def _last_completed_session(start, end, simulated):
    last = None
    day = start
    while day <= end:
        session = session_on(day)
        if session.kind != "closed" and session.close is not None:
            done = dt.datetime.combine(day, session.close, IST)
            if simulated >= done:
                last = day
        day = day.fromordinal(day.toordinal() + 1)
    return last


def _only_closed_between(left, right):
    day = left.fromordinal(left.toordinal() + 1)
    while day < right:
        if session_on(day).kind != "closed":
            return False
        day = day.fromordinal(day.toordinal() + 1)
    return True


_SECURITY_KINDS = (
    "listing", "rename", "delisting", "suspension", "resumption",
    "exchange_change", "merger", "isin",
)
_LISTING_KINDS = (
    "listing", "rename", "delisting", "suspension", "resumption", "exchange_change",
)
_SECURITY_OBSERVATION_COLUMNS = (
    "observation_id", "event_id", "security_id", "kind", "symbol", "exchange", "isin",
    "successor_security_id", "effective_from", "effective_to", "known_from", "known_at",
    "source", "corrects_observation_id",
)
_MEMBERSHIP_OBSERVATION_COLUMNS = (
    "observation_id", "event_id", "index_id", "security_id", "published_symbol",
    "published_exchange", "record_kind", "effective_from", "effective_to",
    "coverage_from", "coverage_to", "known_from", "known_at", "source",
    "corrects_observation_id",
)


def _security_observation_row(record):
    kind = _token(record.get("kind"), "kind")
    if kind not in _SECURITY_KINDS:
        raise StoreError("kind %s is not a security observation" % kind)
    row = {
        "observation_id": _identifier(record.get("observation_id"), "observation_id"),
        "event_id": _identifier(record.get("event_id"), "event_id"),
        "security_id": _identifier(record.get("security_id"), "security_id"),
        "kind": kind,
        "symbol": None,
        "exchange": None,
        "isin": None,
        "successor_security_id": None,
        "effective_from": _observation_date(record.get("effective_from"), "effective_from"),
        "effective_to": _optional_observation_date(record.get("effective_to"), "effective_to"),
        "known_from": _observation_date(record.get("known_from"), "known_from"),
        "known_at": _optional_known_at(record.get("known_at")),
        "source": _token(record.get("source"), "source"),
        "corrects_observation_id": _optional_identifier(
            record.get("corrects_observation_id"), "corrects_observation_id",
        ),
    }
    if kind in _LISTING_KINDS:
        symbol, exchange = _listing_identity(record)
        row["symbol"] = symbol
        row["exchange"] = exchange
    elif record.get("symbol") not in (None, "") or record.get("exchange") not in (None, ""):
        symbol, exchange = _listing_identity(record)
        row["symbol"] = symbol
        row["exchange"] = exchange
    if kind == "merger":
        row["successor_security_id"] = _identifier(
            record.get("successor_security_id"), "successor_security_id",
        )
    elif record.get("successor_security_id") not in (None, ""):
        raise StoreError("successor_security_id is only valid on a merger")
    if kind == "isin":
        row["isin"] = _identifier(record.get("isin"), "isin")
    elif record.get("isin") not in (None, ""):
        row["isin"] = _identifier(record.get("isin"), "isin")
    _require_exclusive_end(row["effective_from"], row["effective_to"], "effective_to")
    return row


def _membership_observation_row(record):
    record_kind = _token(record.get("record_kind"), "record_kind")
    if record_kind not in ("spell", "coverage"):
        raise StoreError("record_kind must be spell or coverage")
    row = {
        "observation_id": _identifier(record.get("observation_id"), "observation_id"),
        "event_id": _identifier(record.get("event_id"), "event_id"),
        "index_id": _identifier(record.get("index_id"), "index_id"),
        "security_id": None,
        "published_symbol": None,
        "published_exchange": None,
        "record_kind": record_kind,
        "effective_from": None,
        "effective_to": None,
        "coverage_from": None,
        "coverage_to": None,
        "known_from": _observation_date(record.get("known_from"), "known_from"),
        "known_at": _optional_known_at(record.get("known_at")),
        "source": _token(record.get("source"), "source"),
        "corrects_observation_id": _optional_identifier(
            record.get("corrects_observation_id"), "corrects_observation_id",
        ),
    }
    if record_kind == "spell":
        _reject_present(record, ("coverage_from", "coverage_to"))
        row["security_id"] = _identifier(record.get("security_id"), "security_id")
        if record.get("symbol") not in (None, "") or record.get("exchange") not in (None, ""):
            raise StoreError("a spell stores published_symbol and published_exchange")
        symbol, exchange = _listing_identity(record, "published_symbol", "published_exchange")
        row["published_symbol"] = symbol
        row["published_exchange"] = exchange
        row["effective_from"] = _observation_date(record.get("effective_from"), "effective_from")
        row["effective_to"] = _optional_observation_date(record.get("effective_to"), "effective_to")
        _require_exclusive_end(row["effective_from"], row["effective_to"], "effective_to")
        return row
    _reject_present(record, (
        "security_id", "published_symbol", "published_exchange", "symbol", "exchange",
        "effective_from", "effective_to",
    ))
    row["coverage_from"] = _observation_date(record.get("coverage_from"), "coverage_from")
    row["coverage_to"] = _observation_date(record.get("coverage_to"), "coverage_to")
    _require_exclusive_end(row["coverage_from"], row["coverage_to"], "coverage_to")
    return row


def _listing_identity(record, symbol_field="symbol", exchange_field="exchange"):
    symbol = record.get(symbol_field)
    exchange = record.get(exchange_field)
    if not isinstance(symbol, str) or not symbol.strip() or any(ch.isspace() for ch in symbol.strip()):
        raise StoreError("%s is required" % symbol_field)
    try:
        exchange = normalize_exchange(exchange)
    except SymbolError as exc:
        raise StoreError(str(exc))
    return symbol.strip().upper(), exchange


def _reject_present(record, names):
    for name in names:
        if name in record and record.get(name) not in (None, ""):
            raise StoreError("%s is not valid on this record" % name)


def _identifier(value, label):
    if not isinstance(value, str):
        raise StoreError("%s is required" % label)
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        raise StoreError("%s is required" % label)
    return text


def _optional_identifier(value, label):
    if value is None or value == "":
        return None
    return _identifier(value, label)


def _token(value, label):
    if not isinstance(value, str):
        raise StoreError("%s is required" % label)
    text = value.strip()
    if not text:
        raise StoreError("%s is required" % label)
    return text


def _observation_date(value, label):
    if value is None or value == "":
        raise StoreError("%s is required" % label)
    if isinstance(value, dt.datetime) or not isinstance(value, (dt.date, str)):
        raise StoreError("%s must be a calendar date" % label)
    if isinstance(value, dt.date):
        day = value
    else:
        text = value.strip()
        if "T" in text or not text:
            raise StoreError("%s must be a calendar date" % label)
        try:
            day = dt.date.fromisoformat(text)
        except ValueError:
            raise StoreError("%s is not a calendar date" % label)
    try:
        assert_calendar_covers(day, day)
    except DataError:
        raise StoreError("%s is outside the shipped calendar" % label)
    return day.isoformat()


def _optional_observation_date(value, label):
    if value is None or value == "":
        return None
    return _observation_date(value, label)


def _optional_known_at(value):
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        raise StoreError("known_at is not a timestamp")
    moment = value
    if isinstance(moment, str):
        try:
            moment = dt.datetime.fromisoformat(moment.strip())
        except ValueError:
            raise StoreError("known_at is not a timestamp")
    if not isinstance(moment, dt.datetime) or moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        raise StoreError("known_at must be timezone-aware")
    try:
        moment = ensure_ist(moment).replace(microsecond=0)
    except CalendarError:
        raise StoreError("known_at must be timezone-aware")
    return moment.isoformat()


def _require_exclusive_end(start, end, label):
    if end is not None and end <= start:
        raise StoreError("%s must be after the inclusive start" % label)


def _public_security_observation(row):
    if isinstance(row, sqlite3.Row):
        row = {key: row[key] for key in row.keys()}
    return {name: row.get(name) for name in _SECURITY_OBSERVATION_COLUMNS}


def _public_membership_observation(row):
    if isinstance(row, sqlite3.Row):
        row = {key: row[key] for key in row.keys()}
    return {name: row.get(name) for name in _MEMBERSHIP_OBSERVATION_COLUMNS}


def _public_dataset(row):
    if isinstance(row, sqlite3.Row):
        row = {key: row[key] for key in row.keys()}
    return {
        "dataset_id": row["dataset_id"],
        "version": int(row["version"]),
        "content_hash": row["content_hash"],
        "complete": bool(row["complete"]),
        "created_at": row["created_at"],
        "identity_json": row["identity_json"],
    }


def _public_dataset_finding(row):
    if isinstance(row, sqlite3.Row):
        row = {key: row[key] for key in row.keys()}
    finding = row["finding_json"]
    if isinstance(finding, str):
        finding = json.loads(finding)
    return {
        "dataset_id": row["dataset_id"],
        "severity": row["severity"],
        "finding": finding,
    }


def _dataset_membership_observations(rows, symbols, start, end, membership_as_of, mode):
    """Select Stage 5 spell observations for an unadjusted price-dataset hash.

    Coverage rows have no published listing and stay out. Without an explicit
    cutoff, the returned list is empty and requested_end is not consulted.
    """
    if membership_as_of is None:
        if mode not in (None, ""):
            return [], [{
                "symbol": None,
                "exchange": None,
                "interval": None,
                "session_date": None,
                "timestamp": None,
                "defect_type": "membership_cutoff_required",
                "source": "dataset",
                "severity": "blocking",
                "explanation": "membership_visibility_mode was set without membership_as_of.",
                "observation_id": None,
            }], None, None
        return [], [], None, None
    mode = mode or "session_date"
    interpreted = _interpret_membership_cutoff(mode, membership_as_of)
    if interpreted["error"] is not None:
        return [], [{
            "symbol": None,
            "exchange": None,
            "interval": None,
            "session_date": None,
            "timestamp": None,
            "defect_type": interpreted["error"],
            "source": "dataset",
            "severity": "blocking",
            "explanation": interpreted["explanation"],
            "observation_id": None,
        }], None, mode
    wanted = {(symbol.upper(), exchange.upper()) for symbol, exchange in symbols}
    start_text = start.isoformat()
    end_text = end.isoformat()
    chosen = []
    defects = []
    for row in rows:
        if row.get("record_kind") != "spell":
            continue
        listing = (
            (row.get("published_symbol") or "").upper(),
            (row.get("published_exchange") or "").upper(),
        )
        if listing not in wanted:
            continue
        if not _effective_interval_overlaps(
            row.get("effective_from"), row.get("effective_to"), start_text, end_text,
        ):
            continue
        if mode == "session_date":
            known = row.get("known_from")
            if not known or known > interpreted["date"].isoformat():
                continue
            chosen.append(_public_membership_observation(row))
            continue
        problem = _dataset_known_at_problem(row.get("known_at"))
        if problem is not None:
            defects.append({
                "symbol": listing[0],
                "exchange": listing[1],
                "interval": None,
                "session_date": None,
                "timestamp": None,
                "defect_type": problem,
                "source": "dataset",
                "severity": "blocking",
                "explanation": (
                    "Timestamp membership visibility cannot be established for observation %s. "
                    "known_from was not used as a substitute." % row.get("observation_id")
                ),
                "observation_id": row.get("observation_id"),
            })
            continue
        if _dataset_known_at_value(row.get("known_at")) > interpreted["value"]:
            continue
        chosen.append(_public_membership_observation(row))
    chosen.sort(key=lambda row: row["observation_id"])
    return chosen, defects, interpreted["text"], mode


def _effective_interval_overlaps(effective_from, effective_to, start_text, end_text):
    if not effective_from or effective_from > end_text:
        return False
    if effective_to in (None, ""):
        return True
    return effective_to > start_text


def _interpret_membership_cutoff(mode, as_of):
    if mode not in ("session_date", "timestamp"):
        return {
            "error": "unsupported_visibility_mode",
            "explanation": "membership_visibility_mode must be session_date or timestamp.",
            "value": None, "date": None, "text": None,
        }
    if mode == "session_date":
        if isinstance(as_of, dt.datetime):
            moment = as_of
            if moment.tzinfo is not None and moment.tzinfo.utcoffset(moment) is not None:
                moment = ensure_ist(moment)
            day = moment.date()
        else:
            try:
                day = parse_date(as_of)
            except (TypeError, ValueError):
                return {
                    "error": "invalid_membership_as_of",
                    "explanation": "membership_as_of must be a calendar date in session_date mode.",
                    "value": None, "date": None, "text": None,
                }
        return {
            "error": None, "value": day, "date": day, "text": day.isoformat(), "explanation": None,
        }
    moment = as_of
    if isinstance(moment, str):
        try:
            moment = dt.datetime.fromisoformat(moment)
        except ValueError:
            return {
                "error": "naive_as_of",
                "explanation": "Timestamp membership_as_of requires a timezone-aware timestamp.",
                "value": None, "date": None, "text": None,
            }
    if not isinstance(moment, dt.datetime) or moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        return {
            "error": "naive_as_of",
            "explanation": "Timestamp membership_as_of requires a timezone-aware timestamp.",
            "value": None, "date": None, "text": None,
        }
    try:
        moment = ensure_ist(moment).replace(microsecond=0)
    except CalendarError:
        return {
            "error": "naive_as_of",
            "explanation": "Timestamp membership_as_of requires a timezone-aware timestamp.",
            "value": None, "date": None, "text": None,
        }
    return {
        "error": None, "value": moment, "date": moment.date(),
        "text": moment.isoformat(), "explanation": None,
    }


def _dataset_known_at_problem(raw):
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "known_at_required"
    moment = raw
    if isinstance(moment, str):
        try:
            moment = dt.datetime.fromisoformat(moment)
        except ValueError:
            return "known_at_invalid"
    if not isinstance(moment, dt.datetime) or moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        return "known_at_invalid"
    try:
        ensure_ist(moment)
    except CalendarError:
        return "known_at_invalid"
    return None


def _dataset_known_at_value(raw):
    moment = raw
    if isinstance(moment, str):
        moment = dt.datetime.fromisoformat(moment)
    return ensure_ist(moment).replace(microsecond=0)


def _require_fields(record, names):
    found = {}
    for name in names:
        value = record.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise StoreError("%s is required" % name)
        found[name] = value.strip() if isinstance(value, str) else value
    return found


def _optional_text(value):
    if value is None:
        return None
    return str(value)


def _value_blob(row):
    payload = _public_candle(row)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _fetch_intersects(fetch, start, end):
    return fetch["requested_start"] <= end.isoformat() and fetch["requested_end"] >= start.isoformat()


def _candle_sort_key(row):
    return (row["provider"], row["symbol"], row["exchange"], row["interval"], row["ts_ist"])


def _observation_sort_key(row):
    return (
        row["provider"], row["symbol"], row["exchange"], row["interval"],
        row["ts_ist"], row["fetch_id"],
        json.dumps(
            {name: row.get(name) for name in ("open", "high", "low", "close", "volume", "null_fields")},
            sort_keys=True,
        ),
    )


def _conflict_sort_key(row):
    return json.dumps(row, sort_keys=True)


def _public_observation(row):
    if isinstance(row, sqlite3.Row):
        row = {key: row[key] for key in row.keys()}
    item = _public_candle(row)
    item["fetch_id"] = row["fetch_id"]
    item["usable"] = candle_usable(item)
    return item


def _relevant_action_records(records, view):
    """Records that can affect this as-of, including records that were not applied."""
    mode = view.get("point_in_time")
    as_of_date = view.get("as_of_date")
    if mode not in ("session_date", "timestamp") or not as_of_date:
        return []
    simulated = dt.datetime.fromisoformat(view["as_of"]) if mode == "timestamp" else None
    chosen = []
    for record in records:
        if mode == "session_date":
            known = record.get("known_from")
            if known and known <= as_of_date:
                chosen.append(record)
            continue
        if _known_at_problem(record) is not None or _known_at_value(record) <= simulated:
            chosen.append(record)
    chosen.sort(key=lambda row: row.get("action_id") or "")
    return [_canonical_action_record(row) for row in chosen]


def _canonical_action_record(record):
    return {
        "action_id": record.get("action_id"),
        "event_id": record.get("event_id"),
        "symbol": record.get("symbol"),
        "exchange": record.get("exchange"),
        "method": record.get("method"),
        "terms": dict(record.get("terms") or {}),
        "ex_date": record.get("ex_date"),
        "effective_date": record.get("effective_date"),
        "known_from": record.get("known_from"),
        "known_at": record.get("known_at"),
        "source": record.get("source"),
        "corrects_action_id": record.get("corrects_action_id"),
        "supplied_price_factor": record.get("supplied_price_factor"),
        "supplied_volume_factor": record.get("supplied_volume_factor"),
    }


def _relevant_conflicts(conflicts, view, start, end, lookback_start):
    """Conflicts for sessions in this snapshot. Later sessions stay out."""
    as_of_date = view.get("as_of_date")
    if not as_of_date:
        return []
    floor = parse_date(lookback_start) if lookback_start else start
    last = min(parse_date(end), parse_date(as_of_date))
    rows = []
    for row in conflicts:
        session = row.get("session_date")
        if session and floor.isoformat() <= session <= last.isoformat():
            rows.append(_public_conflict(row))
    rows.sort(key=_conflict_sort_key)
    return rows


def _public_conflict(row):
    if isinstance(row, sqlite3.Row):
        row = {key: row[key] for key in row.keys()}
    return {
        "existing_fetch_id": row["existing_fetch_id"],
        "new_fetch_id": row["new_fetch_id"],
        "provider": row["provider"],
        "symbol": row["symbol"],
        "exchange": row["exchange"],
        "interval": row["interval"],
        "session_date": row["session_date"],
        "ts_ist": row["ts_ist"],
        "existing_values": row["existing_values"],
        "new_values": row["new_values"],
        "resolution": row["resolution"],
    }


def _public_candle(row):
    if isinstance(row, sqlite3.Row):
        row = {key: row[key] for key in row.keys()}
    null_fields = row["null_fields"]
    if isinstance(null_fields, str):
        null_fields = json.loads(null_fields)
    return {
        "provider": row.get("provider"),
        "symbol": row["symbol"],
        "exchange": row["exchange"],
        "interval": row["interval"],
        "ts_original": row["ts_original"],
        "ts_ist": row["ts_ist"],
        "session_date": row["session_date"],
        "open": row["open"],
        "high": row["high"],
        "low": row["low"],
        "close": row["close"],
        "volume": row["volume"],
        "null_fields": list(null_fields or []),
        "price_basis": row["price_basis"],
    }


def _provenance_from_row(row):
    return {
        "fetch_id": row["fetch_id"],
        "provider": row["provider"],
        "storage_permitted": bool(row["storage_permitted"]),
        "retention_restrictions": row["retention_restrictions"],
        "redistribution_restrictions": row["redistribution_restrictions"],
        "source_terms": row["source_terms"],
        "symbol": row["symbol"],
        "exchange": row["exchange"],
        "interval": row["interval"],
        "requested_start": row["requested_start"],
        "requested_end": row["requested_end"],
        "retrieved_at": row["retrieved_at"],
        "price_basis": row["price_basis"],
        "status": row["status"],
        "error": row["error"],
        "limitations": json.loads(row["limitations"] or "[]"),
        "raw_sha256": row["raw_sha256"],
        "schema_version": row["schema_version"],
        "normalizer_version": row["normalizer_version"],
    }


def _sort_findings(findings):
    return sorted(findings, key=lambda row: json.dumps(row, sort_keys=True))


def _same_file_duplicates(points, fetch, source):
    """Equal repeated timestamps in one raw file stay a blocking defect."""
    from india.data.normalize import normalize_points as normalize
    candles, _defects = normalize(
        points, fetch["symbol"], fetch["exchange"], fetch["interval"],
        fetch["price_basis"] or "", source,
    )
    counts = {}
    for candle in candles:
        counts[candle["ts_ist"]] = counts.get(candle["ts_ist"], 0) + 1
    out = []
    for ts_ist, count in sorted(counts.items()):
        if count < 2:
            continue
        sample = next(candle for candle in candles if candle["ts_ist"] == ts_ist)
        out.append({
            "symbol": fetch["symbol"],
            "exchange": fetch["exchange"],
            "interval": fetch["interval"],
            "session_date": sample["session_date"],
            "timestamp": ts_ist,
            "defect_type": "duplicate_timestamp",
            "source": source,
            "severity": "blocking",
            "explanation": (
                "Raw fetch %s repeats timestamp %s %d times. Extra copies were not merged into a new price."
                % (fetch["fetch_id"], ts_ist, count)
            ),
        })
    return out


def _accept_decision(existing, incoming):
    """First usable value wins. A later usable value may fill a null or invalid candle."""
    if existing is None:
        return "insert"
    if values_equal(existing, incoming):
        return "duplicate"
    if not candle_usable(existing) and candle_usable(incoming):
        return "repair"
    return "conflict"


def _replay(loaded):
    """Replay committed fetches in retrieval order.

    Every normalized point becomes an observation. A different usable value
    does not replace a valid accepted candle. A usable value can replace a
    null or invalid one. The earlier observation stays in the replay.
    """
    accepted = {}
    conflicts = []
    observations = []
    order = []
    for fetch, document in loaded:
        if fetch["status"] == "error" or document.get("status") == "error":
            continue
        candles, _defects = normalize_points(
            document.get("points") or [], fetch["symbol"], fetch["exchange"],
            fetch["interval"], fetch["price_basis"] or document.get("price_basis") or "",
            fetch["provider"],
        )
        for candle in candles:
            key = (fetch["provider"], candle["symbol"], candle["exchange"], candle["interval"], candle["ts_ist"])
            incoming = dict(candle)
            incoming["fetch_id"] = fetch["fetch_id"]
            incoming["provider"] = fetch["provider"]
            observations.append(incoming)
            decision = _accept_decision(accepted.get(key), incoming)
            if decision == "insert":
                accepted[key] = incoming
                order.append(key)
                continue
            if decision == "repair":
                accepted[key] = incoming
                continue
            if decision == "duplicate":
                continue
            conflicts.append({
                "existing_fetch_id": accepted[key]["fetch_id"],
                "new_fetch_id": fetch["fetch_id"],
                "provider": fetch["provider"],
                "symbol": candle["symbol"],
                "exchange": candle["exchange"],
                "interval": candle["interval"],
                "session_date": candle["session_date"],
                "ts_ist": candle["ts_ist"],
                "existing_values": _value_blob(accepted[key]),
                "new_values": _value_blob(incoming),
                "resolution": "unresolved",
            })
    return {
        "candles": [accepted[key] for key in order],
        "conflicts": conflicts,
        "observations": observations,
    }
