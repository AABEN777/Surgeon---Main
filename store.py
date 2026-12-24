"""
Persistence.

GitHub Actions gives us no disk between runs, so anything Surgeon needs to
remember — what it already alerted on, which positions are open, which
channels mentioned what — lives in Supabase.

Everything degrades to in-memory if credentials are absent, so the whole
system still runs and tests offline. A missing database must never take the
scanner down; it just makes it forgetful.
"""

from __future__ import annotations

import time
import json
import logging
from typing import Any, Optional

import requests

import config

log = logging.getLogger("surgeon.store")

_session = requests.Session()
_session.headers.update({"User-Agent": config.USER_AGENT})

# in-memory fallback
_mem: dict[str, list[dict]] = {"signals": [], "mentions": [],
                               "positions": [], "watchlist": [],
                               "meta_terms": [], "token_buyers": [],
                               "smart_wallets": []}


class Store:
    """Thin Supabase REST client. No SDK, no migrations, no ORM."""

    def __init__(self, url: str = "", key: str = ""):
        self.url = (url or config.SUPABASE_URL).rstrip("/")
        self.key = key or config.SUPABASE_KEY
        self.live = bool(self.url and self.key)
        if not self.live:
            log.warning("Supabase not configured — using in-memory store. "
                        "State will not survive this run.")

    # ── plumbing ──────────────────────────────────────────────────
    def _headers(self, extra: Optional[dict] = None) -> dict:
        h = {
            "apikey": self.key,
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
        }
        if extra:
            h.update(extra)
        return h

    def _req(self, method: str, table: str, params: Optional[dict] = None,
             body: Any = None, extra_headers: Optional[dict] = None,
             timeout: int = 15):
        if not self.live:
            return None
        url = f"{self.url}/rest/v1/{table}"
        try:
            r = _session.request(method, url, headers=self._headers(extra_headers),
                                 params=params, json=body, timeout=timeout)
            if r.status_code in (200, 201, 204):
                if r.text and r.text.strip():
                    try:
                        return r.json()
                    except ValueError:
                        return None
                return []
            log.warning("supabase %s %s -> %s %s", method, table,
                        r.status_code, r.text[:200])
            return None
        except Exception as e:
            log.warning("supabase %s %s failed: %s", method, table, e)
            return None

    @staticmethod
    def _mem_filter(rows: list[dict], params: Optional[dict]) -> list[dict]:
        """
        Apply PostgREST-style filters to the in-memory store.

        Without this the fallback returned every row regardless of filter,
        so offline runs silently disagreed with live ones — closed positions
        still showed as open, and a CA mentioned once looked like consensus.
        """
        if not params:
            return list(rows)

        ops = {
            # Booleans arrive as true/false from PostgREST filters but
            # stringify as True/False in Python.
            "eq":  lambda a, b: str(a) == b or (
                isinstance(a, bool) and str(a).lower() == str(b).lower()),
            "neq": lambda a, b: str(a) != b,
            "gt":  lambda a, b: float(a or 0) >  float(b),
            "gte": lambda a, b: float(a or 0) >= float(b),
            "lt":  lambda a, b: float(a or 0) <  float(b),
            "lte": lambda a, b: float(a or 0) <= float(b),
            # PostgREST's case-insensitive match, with * as its wildcard.
            # Without it here an ilike filter was silently ignored in the
            # in-memory store, so a lookup returned every row instead of the
            # one it asked for.
            # in.(a,b,"c") — used by the repeat-signal lookup.
            "in": lambda a, b: str(a) in {
                v.strip().strip('"') for v in b.strip()[1:-1].split(",")},
            "ilike": lambda a, b: (
                str(a or "").lower() == b.lower() if "*" not in b
                else __import__("fnmatch").fnmatch(str(a or "").lower(),
                                                   b.lower())),
        }
        out = list(rows)
        for field, expr in params.items():
            if field in ("select", "order", "limit", "on_conflict"):
                continue
            if not isinstance(expr, str) or "." not in expr:
                continue
            op, _, val = expr.partition(".")
            fn = ops.get(op)
            if not fn:
                continue
            kept = []
            for r in out:
                try:
                    if fn(r.get(field), val):
                        kept.append(r)
                except (TypeError, ValueError):
                    continue
            out = kept

        order = params.get("order")
        if order:
            # PostgREST syntax: "col.asc", "col.desc.nullsfirst", ...
            parts = order.split(".")
            key = parts[0]
            direction = parts[1] if len(parts) > 1 else "asc"
            nulls = parts[2] if len(parts) > 2 else ""
            desc = direction.startswith("desc")
            nulls_first = ("nullsfirst" in nulls) or (not nulls and desc)

            def sort_key(r):
                v = r.get(key)
                missing = v is None
                rank = 0 if (missing == nulls_first) else 1
                if desc:
                    rank = 1 - rank
                return (rank, v if not missing else 0)

            out.sort(key=sort_key, reverse=desc)

        limit = params.get("limit")
        if limit:
            try:
                out = out[:int(limit)]
            except ValueError:
                pass
        return out

    def select(self, table: str, params: Optional[dict] = None) -> list[dict]:
        if not self.live:
            return self._mem_filter(_mem.get(table, []), params)
        return self._req("GET", table, params=params) or []

    def insert(self, table: str, rows: list[dict] | dict) -> list[dict]:
        rows = rows if isinstance(rows, list) else [rows]
        if not self.live:
            _mem.setdefault(table, []).extend(rows)
            return rows
        return self._req("POST", table, body=rows,
                         extra_headers={"Prefer": "return=representation"}) or []

    def upsert(self, table: str, rows: list[dict] | dict,
               on_conflict: str = "id") -> list[dict]:
        rows = rows if isinstance(rows, list) else [rows]
        if not self.live:
            store = _mem.setdefault(table, [])
            # on_conflict may name several columns ("ca,chain"). Treating it
            # as one field made every row match the first, so a second token
            # overwrote the first instead of being added — offline runs would
            # have reported a working cache that was silently losing entries.
            keys = [k.strip() for k in str(on_conflict).split(",") if k.strip()]
            for row in rows:
                match = next(
                    (r for r in store
                     if all(r.get(k) == row.get(k) for k in keys)), None)
                if match:
                    match.update(row)
                else:
                    store.append(row)
            return rows
        return self._req("POST", table, params={"on_conflict": on_conflict},
                         body=rows,
                         extra_headers={"Prefer": "resolution=merge-duplicates,"
                                                  "return=representation"}) or []

    def update(self, table: str, match: dict, changes: dict) -> list[dict]:
        if not self.live:
            out = []
            for row in _mem.get(table, []):
                if all(row.get(k) == v for k, v in match.items()):
                    row.update(changes)
                    out.append(row)
            return out
        params = {k: f"eq.{v}" for k, v in match.items()}
        return self._req("PATCH", table, params=params, body=changes,
                         extra_headers={"Prefer": "return=representation"}) or []

    # ── alert dedupe ──────────────────────────────────────────────
    def recently_alerted(self, minutes: Optional[int] = None) -> dict[str, float]:
        """
        {ca: last_alert_epoch} inside the window.

        Deliberately keyed on time alone. v1 suppressed alerts for anything
        already being tracked, which silenced every repeat signal.
        """
        window = (minutes if minutes is not None
                  else config.REALERT_COOLDOWN_MINUTES)
        cutoff = time.time() - window * 60
        params = {
            "select": "ca,alerted_at",
            "alerted_at": f"gte.{cutoff}",
            "order": "alerted_at.desc",
            "limit": "500",
        }
        # Only rows that were actually sent start the cooldown. Rows recorded
        # without an alert (below the floor, muted, filtered, or a failed
        # send) used to count too, so a token that was merely tracked went
        # quiet for three hours and could not alert when it later qualified.
        if config.REALERT_COOLDOWN_SENT_ONLY:
            params["alert_sent"] = "eq.true"
        rows = self.select("signals", params)
        out: dict[str, float] = {}
        for r in rows:
            ca = r.get("ca")
            ts = float(r.get("alerted_at") or 0)
            if ca and ts > out.get(ca, 0):
                out[ca] = ts
        return out

    # ── signals ───────────────────────────────────────────────────
    def record_signal(self, ev, adapter, sent_ok: bool,
                      send_error: str = "") -> dict:
        m, s, c = ev.market, ev.safety, ev.conviction
        row = {
            "ca":              m.ca,
            "chain":           ev.chain,
            "name":            m.name,
            "symbol":          m.symbol,
            "tier":            ev.tier.tier,
            "conviction":      c.score,
            "band":            c.band,
            "momentum":        c.momentum,
            "launch_phase":    c.launch,
            "narrative":       c.narrative,
            "session":         c.session,
            "entry_price":     m.price_usd,
            "liquidity_usd":   m.liquidity_usd,
            "fdv":             m.fdv,
            "volume_24h":      m.volume_24h,
            "change_5m":       m.change_5m,
            "change_1h":       m.change_1h,
            "age_hours":       m.age_hours if m.age_known else None,
            "dex":             m.dex,
            "launchpad":       m.launchpad,
            "social_channels": c.social_channels,
            "smart_wallets":   c.smart_wallets,
            "safety_verdict":  s.verdict,
            # Needed by the watcher: DEV_SOLD compares the deployer's holding
            # now against what it was at signal time. Without this the check
            # could never fire, because there was nothing to compare against.
            "creator_holds_pct": s.creator_holds_pct,
            "dev_held":        (s.creator_holds_pct or 0) > 0.01,
            "top_holder_pct":  s.top_holder_pct,
            "lp_locked_pct":   s.lp_locked_pct,

            # Everything below is computed on every signal and was being
            # discarded. Six of the ten items in RESEARCH.md could not be
            # tested against King's own trades for want of these, and three
            # rules that already shipped — unproven, clusters, LP_PULLABLE —
            # could never be verified either. Cheap to keep, impossible to
            # reconstruct afterwards.
            # The rug score itself, and which scale it was read on. Never
            # stored, so "why is every token 1?" could not be answered from
            # the data — only guessed at. RugCheck serves a legacy score in
            # the thousands and a normalised 0-100, and without keeping both
            # the number and the scale there is no way to tell a genuinely
            # clean token from a field we are misreading.
            "risk_raw":            s.risk_raw,
            "risk_scale":          s.risk_scale,
            "holder_count":        s.holder_count,
            "top10_pct":           s.top10_pct,
            "insider_pct":         s.insider_pct,
            "lp_top_unlocked_pct": s.lp_top_unlocked_pct,
            "cluster_wallets":     s.cluster_wallets,
            # Public presence. Untested on King's own trades — nothing is
            # scored on it yet — but it cannot be tested until it is stored,
            # which is exactly where the nine market fields were.
            "has_twitter":         m.has_twitter,
            "has_website":         m.has_website,
            "has_telegram":        m.has_telegram,
            "volume_1h":           m.volume_1h,
            "volume_5m":           m.volume_5m,
            "buys_5m":             m.buys_5m,
            "sells_5m":            m.sells_5m,
            "safety_sources":  ",".join(s.sources),
            "unavailable":     ",".join(s.unavailable),
            "breakdown":       c.explain(),
            "from_watchlist":  getattr(ev, "from_watchlist", False),
            "alerted_at":      time.time(),
            "alert_sent":      sent_ok,
            # Why an alert did not arrive. "alert_sent: false" covered two
            # completely different situations — below the floor, and tried
            # and failed — which made a 74-scoring token that peaked +2,371%
            # indistinguishable from one that was correctly filtered.
            "send_error":      (send_error or "")[:200],
            "outcome":         "pending",
        }
        self.insert("signals", row)
        return row

    def open_positions(self, chain: Optional[str] = None) -> list[dict]:
        params = {"select": "*", "outcome": "eq.pending",
                  "order": "alerted_at.desc", "limit": "200"}
        if chain:
            params["chain"] = f"eq.{chain}"
        return self.select("signals", params)

    def preflight(self) -> tuple[bool, str]:
        """
        Can the database actually accept a signal?

        Twice this week a missing column cost hours: the scan ran perfectly,
        found tokens, sent alerts, and stored nothing, because one unknown
        field rejects the whole insert. Everything looked healthy, and only
        the watchdog noticed — several hours later.

        This writes one row with every field record_signal writes, then
        deletes it. If a column is missing the failure arrives in the first
        second rather than the sixth hour.
        """
        if not self.live:
            return True, "in-memory store — nothing to check"

        # Every key below must be one record_signal actually writes. A field
        # that does not exist makes the probe fail on a phantom and refuse to
        # scan — which is what price_usd did, having never been a column.
        # The test suite checks this in both directions now.
        canary = f"__preflight_{int(time.time())}"
        probe = {
            "ca": canary, "chain": "solana", "name": "preflight",
            "symbol": "PRE", "tier": "first_moon", "band": "SKIP",
            "conviction": 0, "momentum": "WEAK", "launch_phase": "TOO_EARLY",
            "narrative": "", "session": "NORMAL", "launchpad": "",
            "dex": "", "entry_price": 0.0,
            "liquidity_usd": 0.0, "fdv": 0.0, "volume_24h": 0.0,
            "volume_1h": 0.0, "volume_5m": 0.0, "buys_5m": 0, "sells_5m": 0,
            "change_1h": 0.0, "change_5m": 0.0, "age_hours": 0.0,
            "smart_wallets": 0, "social_channels": 0.0,
            "safety_verdict": "UNVERIFIED", "safety_sources": "",
            "unavailable": "", "creator_holds_pct": 0.0, "dev_held": False,
            "top_holder_pct": 0.0, "top10_pct": 0.0, "insider_pct": 0.0,
            "lp_locked_pct": 0.0, "lp_top_unlocked_pct": 0.0,
            "holder_count": 0, "cluster_wallets": 0,
            "has_twitter": False, "has_website": False,
            "has_telegram": False,
            "risk_raw": 0.0, "risk_scale": "",
            "breakdown": "preflight", "from_watchlist": False,
            "alerted_at": time.time(), "alert_sent": False,
            "send_error": "preflight", "outcome": "DATA_ERROR",
            "missed_checks": 0,
        }
        try:
            res = self._req("POST", "signals", body=probe,
                            extra_headers={"Prefer": "return=minimal"})
        except Exception as e:
            return False, f"could not reach the database: {e}"
        finally:
            try:
                self._req("DELETE", "signals", params={"ca": f"eq.{canary}"})
            except Exception:
                pass

        if res is None:
            return False, ("the database rejected a signal — a column is "
                           "probably missing. Check the warning above for "
                           "which one, then add it and reload the schema "
                           "cache with: notify pgrst, 'reload schema';")
        return True, "database accepts signals"

    def note_missed_check(self, ca: str, count: int):
        """
        How many consecutive checks have failed to see this token.

        Absence is only evidence when it repeats. A single missing reading is
        usually DexScreener timing out, and treating that as a rug wrote
        -100% into the outcome data every time their API stuttered.
        """
        if not self.live:
            for row in _mem.get("signals", []):
                if row.get("ca") == ca and row.get("outcome") == "pending":
                    row["missed_checks"] = count
            return
        try:
            # body=, not json= — _req takes the payload as `body`. Getting
            # this wrong raised TypeError into the except below, which logged
            # a warning and moved on, so the counter never persisted: every
            # check read 0, incremented to 1, and saved nothing. Positions
            # could never reach the confirmation threshold, so nothing ever
            # closed — not stale positions, not real rugs.
            self._req("PATCH", "signals",
                      params={"ca": f"eq.{ca}", "outcome": "eq.pending"},
                      body={"missed_checks": count})
        except Exception as e:
            # Loud, because a counter that silently fails to persist means
            # positions never close at all.
            log.error("note_missed_check %s FAILED (%s) — positions cannot "
                      "close while this is broken", ca[:10], e)

    def close_position(self, ca: str, outcome: str, exit_type: str,
                       final_pnl: float, peak_pnl: float = 0.0):
        return self.update("signals", {"ca": ca, "outcome": "pending"}, {
            "outcome":    outcome,
            "exit_type":  exit_type,
            "final_pnl":  final_pnl,
            "peak_pnl":   peak_pnl,
            "closed_at":  time.time(),
        })

    # watch_events.signal_id arrives with migrations/001_watch_events_signal_id.sql.
    # Until it is applied the column does not exist, and the watcher keeps
    # the old per-token behaviour rather than failing.
    _signal_events: Optional[bool] = None

    def signal_events_supported(self) -> bool:
        if not self.live:
            return True
        if self._signal_events is None:
            res = self._req("GET", "watch_events",
                            params={"select": "signal_id", "limit": "1"})
            self._signal_events = res is not None
            if not self._signal_events:
                log.warning("watch_events.signal_id missing — events stay keyed "
                            "by token. Apply migrations/001_watch_events_signal_id.sql")
        return self._signal_events

    def mark_watch_event(self, ca: str, event: str, pnl: float,
                         signal_id: Optional[int] = None):
        """Record a fired watch event so it does not repeat every cycle."""
        row = {"ca": ca, "event": event, "pnl": pnl, "fired_at": time.time()}
        if signal_id is not None and self.signal_events_supported():
            row["signal_id"] = signal_id
        return self.insert("watch_events", row)

    def fired_watch_events(self, ca: str, signal_id: Optional[int] = None,
                           since: Optional[float] = None) -> set[str]:
        """
        Events already fired for this position.

        Keyed by signal when the migration is applied, so a later signal on
        the same token starts clean instead of inheriting the earlier
        signal's TP and stop events. Events written before the migration
        have no signal_id; those fired after this position opened still
        belong to it and are included.
        """
        if signal_id is None or not self.signal_events_supported():
            rows = self.select("watch_events",
                               {"select": "event", "ca": f"eq.{ca}",
                                "limit": "50"})
            return {r.get("event") for r in rows if r.get("event")}
        rows = self.select("watch_events",
                           {"select": "event,signal_id,fired_at",
                            "ca": f"eq.{ca}", "limit": "200"})
        out = set()
        for r in rows:
            if not r.get("event"):
                continue
            sid = r.get("signal_id")
            if sid is not None and str(sid) == str(signal_id):
                out.add(r["event"])
            elif sid is None and since is not None \
                    and float(r.get("fired_at") or 0) >= float(since):
                out.add(r["event"])
        return out

    def recently_recorded_unsent(self, minutes: Optional[int] = None) -> set:
        """
        Tokens recorded WITHOUT an alert inside the cooldown window.

        Since unsent rows no longer start the re-alert cooldown, a token
        that keeps failing would be recorded again on every scan. This set
        lets the scanner skip writing a duplicate unsent row while still
        re-evaluating the token, so it can alert later if it qualifies.
        """
        window = (minutes if minutes is not None
                  else config.REALERT_COOLDOWN_MINUTES)
        cutoff = time.time() - window * 60
        try:
            rows = self.select("signals", {
                "select": "ca", "alerted_at": f"gte.{cutoff}",
                "alert_sent": "eq.false", "limit": "2000"})
        except Exception as e:
            log.warning("unsent lookup failed: %s", e)
            return set()
        return {r.get("ca") for r in rows if r.get("ca")}

    def prior_signal_counts(self, cas: list[str]) -> dict[str, int]:
        """
        {ca: number of alerts already SENT for it}.

        Only sent alerts count. A token recorded earlier without an alert
        (below the floor, muted, filtered) and alerted later won 10% (n=40),
        while a repeat of a token that was already alerted won 4.3% (n=588).

        Used by the repeat-signal filter. A lookup failure leaves that token
        out of the result, and an unknown history does not exclude it.
        """
        out: dict[str, int] = {}
        cas = [c for c in dict.fromkeys(cas) if c]
        for i in range(0, len(cas), 50):
            chunk = cas[i:i + 50]
            quoted = ",".join('"' + c.replace('"', '') + '"' for c in chunk)
            try:
                rows = self.select("signals", {
                    "select": "ca", "ca": f"in.({quoted})",
                    "alert_sent": "eq.true", "limit": "10000"})
            except Exception as e:
                log.warning("prior signal lookup failed: %s", e)
                continue
            for c in chunk:
                out.setdefault(c, 0)
            for r in rows:
                ca = r.get("ca")
                if ca in out:
                    out[ca] += 1
        return out

    # ── watchlist ─────────────────────────────────────────────────
    # Tokens rejected only for being too young. Discovery surfaces pools
    # minutes old, the entry-delay filter wants ten minutes, and by the next
    # scan they have dropped out of the new-pool feed. Waiting is correct;
    # forgetting is not.
    def watch_later(self, ca: str, chain: str, age_hours: float,
                    name: str = "", symbol: str = "",
                    reason: str = "too_young") -> bool:
        """
        Park a token, once.

        Discovery re-surfaces the same pools between scans, and an upsert on
        every sighting overwrote first_seen and reset checks to zero — so a
        token could be re-checked repeatedly and still look untouched, and
        could never age out of the queue. Existing entries are left alone.
        """
        existing = self.select("watchlist",
                               {"select": "ca", "ca": f"eq.{ca}", "limit": "1"})
        if existing:
            return False
        self.insert("watchlist", {
            "ca": ca, "chain": chain, "name": name, "symbol": symbol,
            "first_seen": time.time(),
            "first_age_hours": age_hours,
            "checks": 0,
            # Why it is waiting. "too_young" ages into its gates; "unverified"
            # is waiting for a safety source to answer, which usually takes
            # minutes on a fresh EVM launch.
            "park_reason": reason,
        })
        return True

    def due_for_recheck(self, max_age_hours: float = 6.0,
                        min_age_hours: Optional[float] = None,
                        recheck_gap_seconds: int = 240,
                        limit: int = 200) -> list[dict]:
        """
        Parked tokens that have actually aged into range.

        Maturity is computed rather than assumed: a token parked at 0.03h two
        minutes ago is still too young, and re-fetching it only spends a rate
        limit to learn what we already knew. Oldest first, so nothing starves.
        """
        if min_age_hours is None:
            min_age_hours = config.THRESHOLDS["first_moon"]["min_age_hours"]

        now = time.time()
        cutoff = now - max_age_hours * 3600
        # Ordered by least-recently-checked, not oldest-first. Oldest-first
        # meant the same 45 tokens filled every slot on every scan while the
        # rest of the queue was never looked at once.
        rows = self.select("watchlist", {
            "select": "*",
            "first_seen": f"gte.{cutoff}",
            "order": "last_checked.asc.nullsfirst",
            "limit": "600",
        })

        due = []
        for r in rows:
            first_seen = float(r.get("first_seen") or 0)
            born_at = first_seen - float(r.get("first_age_hours") or 0) * 3600
            age_now = (now - born_at) / 3600
            if age_now < min_age_hours:
                continue                      # still inside the delay window
            if int(r.get("checks") or 0) >= config.WATCH["max_watchlist_checks"]:
                continue                      # exhausted, purge will collect it
            last = float(r.get("last_checked") or 0)
            if last and (now - last) < recheck_gap_seconds:
                continue                      # checked moments ago
            r["_age_now"] = round(age_now, 3)
            due.append(r)
            if len(due) >= limit:
                break
        return due

    def purge_watchlist(self, max_age_hours: float = 6.0) -> int:
        """
        Delete entries past their useful life.

        Rows were only ever removed when re-checked, but due_for_recheck
        ignores anything older than the window — so stale entries became
        permanent and buried the fresh ones behind them.
        """
        cutoff = time.time() - max_age_hours * 3600
        max_checks = config.WATCH["max_watchlist_checks"]

        def dead(r):
            return (float(r.get("first_seen") or 0) < cutoff
                    or int(r.get("checks") or 0) >= max_checks)

        if not self.live:
            before = len(_mem.get("watchlist", []))
            _mem["watchlist"] = [r for r in _mem.get("watchlist", [])
                                 if not dead(r)]
            return before - len(_mem["watchlist"])

        stale = self.select("watchlist", {"select": "ca",
                                          "first_seen": f"lt.{cutoff}",
                                          "limit": "500"})
        self._req("DELETE", "watchlist", params={"first_seen": f"lt.{cutoff}"})
        spent = self.select("watchlist", {"select": "ca",
                                          "checks": f"gte.{max_checks}",
                                          "limit": "500"})
        self._req("DELETE", "watchlist", params={"checks": f"gte.{max_checks}"})
        return len(stale) + len(spent)

    def watchlist_size(self, chain: Optional[str] = None) -> int:
        params = {"select": "ca", "limit": "1000"}
        if chain:
            params["chain"] = f"eq.{chain}"
        return len(self.select("watchlist", params))

    def drop_from_watchlist(self, ca: str):
        if not self.live:
            _mem["watchlist"] = [r for r in _mem.get("watchlist", [])
                                 if r.get("ca") != ca]
            return []
        return self._req("DELETE", "watchlist", params={"ca": f"eq.{ca}"})

    def bump_check(self, ca: str, checks: int):
        return self.update("watchlist", {"ca": ca},
                           {"checks": checks + 1, "last_checked": time.time()})

    # ── meta terms ────────────────────────────────────────────────
    def record_meta_terms(self, rows: list[dict]):
        return self.insert("meta_terms", rows) if rows else []

    # ── social mentions ───────────────────────────────────────────
    def record_mentions(self, rows: list[dict]):
        return self.insert("mentions", rows) if rows else []

    def recent_mentions(self, seconds: Optional[int] = None) -> list[dict]:
        window = seconds or config.SOCIAL_WINDOW_SECONDS
        cutoff = time.time() - window
        return self.select("mentions", {
            "select": "ca,chain,channel,seen_at",
            "seen_at": f"gte.{cutoff}",
            "limit": "2000",
        })

    def channels_for(self, ca: str, seconds: Optional[int] = None) -> list[str]:
        window = seconds or config.SOCIAL_WINDOW_SECONDS
        cutoff = time.time() - window
        # ilike, not eq: Telegram carries checksummed EVM addresses in mixed
        # case and DexScreener returns its own, so an exact match found
        # nothing. Same fault as the social counts, in the path that fills
        # the "called by" line on the alert.
        rows = self.select("mentions", {
            "select": "channel",
            "ca": f"ilike.{ca}",
            "seen_at": f"gte.{cutoff}",
            "limit": "100",
        })
        return sorted({r["channel"] for r in rows if r.get("channel")})

    # ── learning ──────────────────────────────────────────────────
    def closed_trades(self, limit: int = 2000) -> list[dict]:
        return self.select("signals", {
            "select": "*",
            "outcome": "neq.pending",
            "order": "closed_at.desc",
            "limit": str(limit),
        })

    def stats(self) -> dict:
        # Backlog rows were signalled hours before anything watched them, so
        # they measure a gap in tracking rather than the quality of a call.
        excluded = {"DATA_ERROR", "BACKLOG_UNTRACKED"}
        closed = [t for t in self.closed_trades()
                  if str(t.get("outcome", "")).upper() not in excluded]
        if not closed:
            return {"trades": 0, "wins": 0, "win_rate": 0.0}
        wins = [t for t in closed
                if str(t.get("outcome", "")).upper() in
                ("WIN", "BIG_WIN", "MOON", "WEAK_WIN")]
        return {
            "trades":   len(closed),
            "wins":     len(wins),
            "win_rate": round(len(wins) / len(closed) * 100, 1),
        }


# module-level default
store = Store()
