#!/usr/bin/env python3
"""
Tests for the bug fixes only (no alert selection filters, no low-volume
changes): cooldown counts sent alerts only, watch events per signal,
EVM clusters, EVM holder rejects, Solana LP-zero exception, EVM smart
money, position cap on revivals and channel calls, rug grading.

    python3 test_bug_fixes.py
"""
import sys
import time
import dataclasses

import scoring
import store as store_mod
from chain_base import TokenMarket, SafetyReport

PASS = FAIL = 0


def check(label, got, want):
    global PASS, FAIL
    ok = got == want
    PASS, FAIL = PASS + ok, FAIL + (not ok)
    print(f"  {'ok  ' if ok else 'FAIL'} {label}: {got}" +
          ("" if ok else f"  (expected {want})"))


def check_true(label, cond):
    check(label, bool(cond), True)


GOOD = TokenMarket(
    ca="Good1", chain="solana", name="Good Dog", symbol="GOOD",
    liquidity_usd=40000, fdv=90000, market_cap=90000,
    volume_24h=200000, volume_1h=90000, volume_5m=60000,
    change_5m=6, change_1h=70, buys_5m=60, sells_5m=20,
    age_hours=0.6, age_known=True, dex="raydium")
SAFE = SafetyReport(ca="Good1", chain="solana", sources=["rugcheck"],
                    top_holder_pct=3.0, holder_count=600, lp_locked_pct=100.0,
                    creator_holds_pct=0.1, risk_raw=1.0)


def test_no_selection_filters():
    print("\nfilters and low-volume changes are not on this branch")
    import config
    check_true("no ALERT_FILTERS config", not hasattr(config, "ALERT_FILTERS"))
    check_true("no selection_failures", not hasattr(scoring, "selection_failures"))
    old = dataclasses.replace(GOOD, age_hours=30, age_known=True,
                              volume_1h=0.0, volume_24h=500000)
    r = scoring.classify_tier(old, "solana", session="NORMAL",
                              tiers=("social_call",))
    check_true("hourly fallback unchanged from main (older token still "
               "borrows 24h volume)",
               not any("vol1h" in f for f in r.failures.get("social_call", [])))


def test_cooldown():
    print("\ncooldown counts sent alerts only")
    import chains
    s = store_mod.Store(url="", key="")
    ad = chains.get_adapter("solana")
    ev = scoring.evaluate(GOOD, SAFE, "solana")
    s.record_signal(ev, ad, sent_ok=False, send_error="below_floor:20")
    check("a below-floor row does not start the cooldown",
          "Good1" in s.recently_alerted(), False)
    check("but it is remembered as recorded unsent",
          "Good1" in s.recently_recorded_unsent(), True)
    s.record_signal(ev, ad, sent_ok=True)
    check("a sent alert starts the cooldown",
          "Good1" in s.recently_alerted(), True)


def test_watch_events_per_signal():
    print("\nwatch events keyed by signal")
    s = store_mod.Store(url="", key="")
    now = time.time()
    s.mark_watch_event("Tok", "TP1", 50.0, signal_id=1)
    check("first signal sees its own event",
          s.fired_watch_events("Tok", signal_id=1, since=now - 10), {"TP1"})
    check("a later signal on the same token starts clean",
          s.fired_watch_events("Tok", signal_id=2, since=now + 100), set())
    s.insert("watch_events", {"ca": "Leg", "event": "TP1", "pnl": 1.0,
                              "fired_at": now - 5000})
    s.insert("watch_events", {"ca": "Leg", "event": "STOP_WARN", "pnl": 1.0,
                              "fired_at": now + 5})
    got = s.fired_watch_events("Leg", signal_id=9, since=now)
    check("legacy event fired during this position still counts",
          got, {"STOP_WARN"})
    check("callers without a signal id keep token-wide behaviour",
          s.fired_watch_events("Tok"), {"TP1"})


def test_evm_safety():
    print("\nEVM safety fixes")
    import chains as chains_mod
    ad = chains_mod.get_adapter("base")
    real_gp, real_cl = ad._apply_goplus, ad._apply_clusters
    calls = []

    def gp_with_holders(rep, ca_l, pair):
        rep.sources.append("goplus")
        rep.top_holder_pct = 25.0
        rep.top10_pct = 40.0
        rep.lp_locked_pct = 100.0
        return True

    def gp_clean(rep, ca_l, pair):
        rep.sources.append("goplus")
        rep.top_holder_pct = 5.0
        rep.top10_pct = 60.0
        rep.lp_locked_pct = 100.0
        return True

    try:
        ad._apply_clusters = lambda rep, ca, pair="": calls.append(ca)
        ad._apply_goplus = gp_with_holders
        rep = ad.safety("0x" + "a" * 40, None)
        check_true("cluster check runs even when GoPlus returned holders",
                   len(calls) == 1)
        check_true("EVM top holder above 20% is a hard reject",
                   any(h.startswith("top_holder_") for h in rep.hard_rejects))
        ad._apply_goplus = gp_clean
        rep = ad.safety("0x" + "b" * 40, None)
        check_true("EVM top 10 above 50% is a hard reject",
                   any(h.startswith("top10_") for h in rep.hard_rejects))
        check_true("small top holder is not rejected",
                   not any(h.startswith("top_holder_") for h in rep.hard_rejects))
    finally:
        ad._apply_goplus, ad._apply_clusters = real_gp, real_cl

    import clusters as cluster_mod
    real_ec = cluster_mod.evm_clusters
    try:
        cluster_mod.evm_clusters = lambda chain, ca, exclude=None: []
        rep = SafetyReport(ca="0x" + "c" * 40, chain="base")
        ad._apply_clusters(rep, "0x" + "c" * 40, "")
        from store import store as live_store
        rows = live_store.select("token_clusters", {"ca": "eq.0x" + "c" * 40})
        check("real cluster lookup records a result", len(rows), 1)
        check("and stores the chain", rows[0].get("chain") if rows else None, "base")
    finally:
        cluster_mod.evm_clusters = real_ec


def test_solana_lp_zero():
    print("\nSolana LP-zero exception")
    import chain_solana
    import chains as chains_mod
    real = chain_solana.http_get

    def payload(creator_balance):
        return {
            "token": {"supply": 1_000_000},
            "creator": "Creator111",
            "creatorBalance": creator_balance,
            "totalHolders": 17900,
            "topHolders": [{"address": "H1", "pct": 3.0}],
            "risks": [],
            "markets": [{"marketType": "raydium",
                         "lp": {"lpLockedPct": 0}}],
        }

    try:
        chain_solana.http_get = lambda *a, **k: payload(0)
        rep = chains_mod.get_adapter("solana").safety("So1111", None)
        check_true("zero LP contradicted by clean holders is treated as unreadable",
                   "lp_unreadable_pool" in rep.flags)
        check_true("and no longer rejects",
                   not any(h.startswith("lp_unlocked") for h in rep.hard_rejects))
        chain_solana.http_get = lambda *a, **k: payload(300_000)
        rep = chains_mod.get_adapter("solana").safety("So1111", None)
        check_true("zero LP with the deployer holding 30% still rejects",
                   any(h.startswith("lp_unlocked") for h in rep.hard_rejects))
    finally:
        chain_solana.http_get = real


def test_evm_smart_money():
    print("\nEVM smart money")
    import smartmoney
    real = smartmoney.http_get
    now = time.time()
    wallet = "0xAbC"
    try:
        smartmoney.http_get = lambda *a, **k: {"result": [
            {"to": "0xabc", "contractAddress": "0xToken1", "timeStamp": str(now - 60)},
            {"to": "0xabc", "contractAddress": "0xOld", "timeStamp": str(now - 99999)},
            {"to": "0xother", "contractAddress": "0xSent", "timeStamp": str(now - 60)},
        ]}
        got = smartmoney._evm_recent_buys("robinhood", wallet, 7200)
        check("recent incoming transfer counts", got, {"0xtoken1"})
        check("a chain without Blockscout returns nothing",
              smartmoney._evm_recent_buys("bsc", wallet, 7200), set())
    finally:
        smartmoney.http_get = real
    src_scan = open("scan.py").read()
    src_an = open("analyze.py").read()
    check_true("scan looks up lowercase EVM addresses",
               ".get(ca.lower(), 0)" in src_scan)
    check_true("analyze looks up lowercase EVM addresses",
               "address.lower()" in src_an)


def test_position_cap_paths():
    print("\nposition cap on every alert path")
    src = open("scan.py").read()
    check("position cap checked in revival and channel-call paths too",
          src.count("blocked, why = portfolio_blocked()"), 3)


def test_rug_grading():
    print("\nrug grading")
    src = open("watch.py").read()
    check_true("vanished-pool close is graded by classify_outcome",
               'store.close_position(ca, "LOSS", "RUGGED"' not in src)
    check_true("no-data max-hold close is graded by classify_outcome",
               'ca, "LOSS", "MAX_HOLD"' not in src)
    import watch
    check("peak 250 then rugged grades MOON", watch.classify_outcome(-100.0, 250.0), "MOON")
    check("peak 20 then rugged stays LOSS", watch.classify_outcome(-100.0, 20.0), "LOSS")


def main():
    print("=" * 64)
    print("BUG FIX TESTS")
    print("=" * 64)
    for t in (test_no_selection_filters, test_cooldown,
              test_watch_events_per_signal, test_evm_safety,
              test_solana_lp_zero, test_evm_smart_money,
              test_position_cap_paths, test_rug_grading):
        try:
            t()
        except Exception as e:
            global FAIL
            FAIL += 1
            print(f"  FAIL {t.__name__} raised {type(e).__name__}: {e}")
    print("\n" + "=" * 64)
    print(f"  {PASS} passed, {FAIL} failed")
    print("=" * 64)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
