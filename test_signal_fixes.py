#!/usr/bin/env python3
"""
Tests for the signal fixes: alert selection filters on every path, the
low-volume fixes, and the bug fixes (cooldown, watch events per signal,
EVM clusters, EVM holder rejects, Solana LP-zero exception, EVM smart
money, rug grading).

    python3 test_signal_fixes.py
"""
import sys
import time
import dataclasses

import config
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


# A clean, accelerating token: accel = 60000*288/200000 = 86.4x, liq/fdv 0.44.
GOOD = TokenMarket(
    ca="Good1", chain="solana", name="Good Dog", symbol="GOOD",
    liquidity_usd=40000, fdv=90000, market_cap=90000,
    volume_24h=200000, volume_1h=90000, volume_5m=60000,
    change_5m=6, change_1h=70, buys_5m=60, sells_5m=20,
    age_hours=0.6, age_known=True, dex="raydium")
SAFE = SafetyReport(ca="Good1", chain="solana", sources=["rugcheck"],
                    top_holder_pct=3.0, holder_count=600, lp_locked_pct=100.0,
                    creator_holds_pct=0.1, risk_raw=1.0)


def ev_for(**changes):
    prior = changes.pop("prior", 0)
    chain = changes.pop("chain", "solana")
    called = changes.pop("called_by", None)
    social = changes.pop("social", 0.0)
    m = dataclasses.replace(GOOD, **changes)
    ev = scoring.evaluate(m, SAFE, chain, social_channels=social)
    ev.prior_signals = prior
    if called:
        ev.called_by = called
    return ev


def test_filters():
    print("\nalert selection filters")
    base = ev_for()
    check_true("fixture clears the old gates", base.should_track)
    check_true("a clean accelerating token still alerts", base.should_alert)

    cases = [
        ("5m volume under $500 is filtered", dict(volume_5m=300), "volume_5m"),
        ("no trades in 5m does not alert (NO_ACTIVITY reject)", dict(buys_5m=0, sells_5m=0), ""),
        ("97%+ buys is filtered", dict(buys_5m=99, sells_5m=1), "buy_share_5m"),
        ("all buys and no sells is filtered", dict(buys_5m=40, sells_5m=0), "buy_share_5m"),
        ("channel mention is filtered", dict(social=1.0), "channel_mention"),
        ("called token is filtered", dict(called_by=["Blessed"]), "channel_call"),
        ("repeat signal is filtered", dict(prior=1), "repeat_signal"),
        ("token 3h or older is filtered", dict(age_hours=3.5), "age"),
        ("blocked venue is filtered", dict(dex="pons-v2"), "venue"),
        ("tokenised stock is filtered",
         dict(name="Tesla xStock"), "tokenised_stock_or_etf"),
        ("liquidity >= 1.5x FDV is filtered",
         dict(liquidity_usd=160000, fdv=90000), "liquidity/fdv"),
        ("liquidity >= FDV is filtered",
         dict(liquidity_usd=95000, fdv=90000), "liquidity/fdv"),
        ("acceleration under 70x is filtered",
         dict(volume_5m=20000), "volume_accel"),
    ]
    for label, changes, reason in cases:
        ev = ev_for(**changes)
        blocked = not ev.should_alert
        named = (not ev.should_track) or any(
            f.startswith(reason) for f in ev.filter_failures)
        check_true(label, blocked and named)
        if "NO_ACTIVITY" not in label:
            check_true(label + " — still tracked", ev.should_track)

    print("\nmissing data does not exclude")
    ev = ev_for(volume_5m=0.0)
    check_true("unreported 5m volume is not treated as low", ev.should_alert)
    ev = ev_for(buys_5m=0, sells_5m=0, volume_5m=0.0)
    check_true("unreported 5m figures do not trip the no-trade filter",
               not any(f == "no_trades_5m" for f in ev.filter_failures))
    ev = ev_for(buys_5m=0, sells_5m=0, volume_5m=60000)
    check_true("zero trades with reported 5m volume trips the no-trade filter",
               "no_trades_5m" in scoring.selection_failures(ev))
    ev = ev_for(prior=None)
    check_true("unknown history does not count as a repeat", ev.should_alert)
    ev = ev_for(age_known=False, age_hours=999.0)
    check_true("unknown age is not treated as old",
               not any(f.startswith("age") for f in scoring.selection_failures(ev)))
    ev = ev_for(fdv=0.0)
    check_true("unknown FDV does not trip the liquidity/FDV rule",
               not any("liquidity/fdv" in f for f in ev.filter_failures))

    print("\nfilters can be tuned or switched off")
    old = config.ALERT_FILTERS["min_volume_accel"]
    config.ALERT_FILTERS["min_volume_accel"] = 20
    check_true("lower acceleration floor lets 28.8x through",
               ev_for(volume_5m=20000).should_alert)
    config.ALERT_FILTERS["min_volume_accel"] = old
    config.ALERT_FILTERS["enabled"] = False
    check_true("disabling filters restores old behaviour",
               ev_for(volume_5m=300).should_alert)
    config.ALERT_FILTERS["enabled"] = True


def test_hourly_fallback():
    print("\nhourly volume fallback")
    # Older than an hour with nothing traded in the last hour: the 24h total
    # must not stand in for the hourly figure.
    old = dataclasses.replace(GOOD, age_hours=30, age_known=True,
                              volume_1h=0.0, volume_24h=500000)
    r = scoring.classify_tier(old, "solana", session="NORMAL",
                              tiers=("social_call",))
    check_true("old token with zero 1h volume fails the volume gate",
               any("vol1h" in f for f in r.failures.get("social_call", [])))
    young = dataclasses.replace(GOOD, age_hours=0.5, age_known=True,
                                volume_1h=0.0, volume_24h=90000)
    r = scoring.classify_tier(young, "solana", session="NORMAL",
                              tiers=("first_moon",))
    check_true("young token still uses lifetime volume",
               not any("vol1h" in f for f in r.failures.get("first_moon", [])))


def test_cooldown_and_history():
    print("\ncooldown and repeat history")
    import chains
    s = store_mod.Store(url="", key="")
    ad = chains.get_adapter("solana")
    ev = scoring.evaluate(GOOD, SAFE, "solana")
    s.record_signal(ev, ad, sent_ok=False, send_error="below_floor:20")
    check("a below-floor row does not start the cooldown",
          "Good1" in s.recently_alerted(), False)
    check("and does not count as a prior alert",
          s.prior_signal_counts(["Good1"]).get("Good1"), 0)
    s.record_signal(ev, ad, sent_ok=True)
    check("a sent alert starts the cooldown",
          "Good1" in s.recently_alerted(), True)
    check("and counts as a prior alert",
          s.prior_signal_counts(["Good1", "Other"]).get("Good1"), 1)
    check("unknown token has no prior alerts",
          s.prior_signal_counts(["Other"]).get("Other"), 0)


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
    import chain_evm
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

    # Run the real cluster lookup against the in-memory store. It used to
    # raise AttributeError on self.chain, which was swallowed.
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


def test_paths_share_filters_and_cap():
    print("\nevery alert path")
    src = open("scan.py").read()
    check("position cap checked in revival and channel-call paths too",
          src.count("blocked, why = portfolio_blocked()"), 3)
    check_true("revival records prior alerts",
               src.count("prior_signal_counts") >= 3)


def test_rug_grading():
    print("\nrug grading")
    src = open("watch.py").read()
    check_true("vanished-pool close is graded by classify_outcome",
               'store.close_position(ca, "LOSS", "RUGGED"' not in src)
    check_true("no-data max-hold close is graded by classify_outcome",
               'ca, "LOSS", "MAX_HOLD"' not in src)


def main():
    print("=" * 64)
    print("SIGNAL FIX TESTS")
    print("=" * 64)
    for t in (test_filters, test_hourly_fallback, test_cooldown_and_history,
              test_watch_events_per_signal, test_evm_safety,
              test_solana_lp_zero, test_evm_smart_money,
              test_paths_share_filters_and_cap, test_rug_grading):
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
