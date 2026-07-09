"""
Integration tests validating that the warmup architecture produces
identical market data and feature states across all three paths.
"""
import asyncio
import json
import pytest

from market_data import MarketDataEngine
from feature_store import FeatureEngine


def _make_1m_candle(i: int, base_price: float = 62000.0) -> dict:
    """Generate a synthetic 1-minute REST candle dict."""
    noise = (i % 7 - 3) * 20.0
    p = base_price + noise
    return {
        "start": str(1720476000 + i * 60),
        "open": str(p),
        "high": str(p + 30.0),
        "low": str(p - 25.0),
        "close": str(p + 5.0),
        "volume": str(0.5 + (i % 5) * 0.1),
    }


def _feed_direct(n_candles: int = 70) -> tuple[MarketDataEngine, FeatureEngine]:
    """Feed n_candles 1-minute candles directly through _apply_candle."""
    mde = MarketDataEngine()
    fe = FeatureEngine()
    for i in range(n_candles):
        mde._apply_candle(_make_1m_candle(i))
    return mde, fe


def _compute_features(mde: MarketDataEngine, fe: FeatureEngine):
    """Call feature_engine.compute() with a minimal populated snapshot."""
    snap = mde.snapshot
    snap.bids = [(62100.0, 0.5), (62090.0, 1.0)]
    snap.asks = [(62110.0, 0.5), (62120.0, 1.0)]
    snap.best_bid = 62100.0
    snap.best_ask = 62110.0
    snap.mid_price = 62105.0
    snap.mark_price = 62105.0
    snap.equity = 10000.0
    return fe.compute(snap)


# ---------------------------------------------------------------------------
# 1. After checkpoint restore, feature outputs must be bit-identical
# ---------------------------------------------------------------------------

def test_get_state_restore_state_produces_identical_features():
    """After checkpoint restore, feature outputs must be bit-identical to the original."""
    # Feed 70 candles to mde_a
    mde_a, fe_a = _feed_direct(70)

    # Save state from both engines
    md_state = mde_a.get_state()
    fe_state = fe_a.get_state()

    # Restore onto fresh instances
    mde_b = MarketDataEngine()
    fe_b = FeatureEngine()
    mde_b.restore_state(md_state)
    fe_b.restore_state(fe_state)

    # Verify expected 3m bar count from 70 candles
    assert len(mde_a.snapshot.candles_3m) == 23, (
        f"Expected 23 3m bars after 70 candles, got {len(mde_a.snapshot.candles_3m)}"
    )

    # Feed one more 1-min candle to both symmetrically (does NOT emit a new 3m bar —
    # buffer was {69} after last emission at i=69; adding i=70 gives len=2)
    next_candle = _make_1m_candle(70)

    mde_a._apply_candle(next_candle)
    feats_a = _compute_features(mde_a, fe_a)
    assert feats_a is not None, "Expected features after candle 71"

    mde_b._apply_candle(next_candle)
    feats_b = _compute_features(mde_b, fe_b)
    assert feats_b is not None, "Expected features after candle 71"

    assert abs(feats_a.atr_14 - feats_b.atr_14) < 1e-9, (
        f"ATR mismatch: {feats_a.atr_14} vs {feats_b.atr_14}"
    )
    assert abs(feats_a.bb_upper - feats_b.bb_upper) < 1e-9, (
        f"BB upper mismatch: {feats_a.bb_upper} vs {feats_b.bb_upper}"
    )
    assert abs(feats_a.bb_lower - feats_b.bb_lower) < 1e-9, (
        f"BB lower mismatch: {feats_a.bb_lower} vs {feats_b.bb_lower}"
    )
    assert abs(feats_a.bandwidth_percentile - feats_b.bandwidth_percentile) < 1e-9, (
        f"Bandwidth percentile mismatch: {feats_a.bandwidth_percentile} vs {feats_b.bandwidth_percentile}"
    )
    assert abs(feats_a.atr_percentile - feats_b.atr_percentile) < 1e-9, (
        f"ATR percentile mismatch: {feats_a.atr_percentile} vs {feats_b.atr_percentile}"
    )
    assert abs(feats_a.volume_percentile - feats_b.volume_percentile) < 1e-9, (
        f"Volume percentile mismatch: {feats_a.volume_percentile} vs {feats_b.volume_percentile}"
    )


# ---------------------------------------------------------------------------
# 2. 1m→3m aggregation math
# ---------------------------------------------------------------------------

def test_70_one_minute_candles_produce_at_least_21_three_minute_bars():
    """Verify the 1m→3m aggregation: 70 candles must produce >= 21 bars.

    The _apply_candle buffer emits the oldest 3 bars when len >= 4.
    Emissions occur at i=3,6,9,...,69 (every 3rd candle starting from i=3),
    giving floor(70/3) = 23 bars total.
    """
    mde, _ = _feed_direct(70)
    n_bars = len(mde.snapshot.candles_3m)
    assert n_bars >= 21, (
        f"Expected >= 21 3m bars, got {n_bars}"
    )


# ---------------------------------------------------------------------------
# 3. Feature computation after 70 candles returns a valid snapshot
# ---------------------------------------------------------------------------

def test_features_computed_after_preload_are_not_none():
    """After feeding 70 candles, feature_engine.compute() must return a result."""
    mde, fe = _feed_direct(70)
    feats = _compute_features(mde, fe)
    assert feats is not None


# ---------------------------------------------------------------------------
# 4. End-to-end pipeline via _route (simulating the raw_queue path)
# ---------------------------------------------------------------------------

async def test_preload_candle_pipeline_via_raw_queue():
    """Inject candles as WS messages through _route → _apply_candle path."""
    mde = MarketDataEngine()
    candles_1m = [_make_1m_candle(i) for i in range(70)]

    # Simulate what market_data.run() does: pull from queue and call _route
    raw_queue: asyncio.Queue = asyncio.Queue()

    # Inject into raw_queue as WS messages (same format as _preload injects)
    for c in candles_1m:
        msg = {"channel": "candles", "events": [{"candles": [c]}]}
        await raw_queue.put(msg)

    # Drain the queue through _route (same single pipeline principle)
    while not raw_queue.empty():
        msg = await raw_queue.get()
        mde._route(msg)
        raw_queue.task_done()

    assert len(mde.snapshot.candles_3m) >= 21, (
        f"Pipeline injection produced only {len(mde.snapshot.candles_3m)} bars"
    )


# ---------------------------------------------------------------------------
# 5. get_state() output is JSON-serialisable (checkpoint round-trip)
# ---------------------------------------------------------------------------

def test_get_state_is_json_serialisable():
    """Checkpoint state must be round-trippable through json.dumps/loads."""
    mde, fe = _feed_direct(70)
    md_state = mde.get_state()
    fe_state = fe.get_state()

    # Must not raise
    md_json = json.dumps(md_state)
    fe_json = json.dumps(fe_state)
    md_loaded = json.loads(md_json)
    fe_loaded = json.loads(fe_json)

    # Structural assertions to confirm round-trip fidelity
    assert md_loaded["candles_3m"][-1]["ts"] == md_state["candles_3m"][-1]["ts"]
    assert fe_loaded["atr_value"] == fe_state["atr_value"]


# ---------------------------------------------------------------------------
# 6. Restore state without new data must not crash
# ---------------------------------------------------------------------------

def test_restore_state_does_not_affect_future_bars_if_no_new_data():
    """Restoring state and computing immediately (without new candles) must not crash."""
    mde_a, fe_a = _feed_direct(70)
    mde_b = MarketDataEngine()
    fe_b = FeatureEngine()
    mde_b.restore_state(mde_a.get_state())
    fe_b.restore_state(fe_a.get_state())
    feats = _compute_features(mde_b, fe_b)
    assert feats is not None


# ---------------------------------------------------------------------------
# 7. Checkpoint restore with pre-populated histories (else branch in compute)
# ---------------------------------------------------------------------------

def test_checkpoint_restore_with_populated_histories():
    """After restoring a checkpoint that contains non-empty bandwidth/volume/ATR
    histories, feature outputs must be bit-identical to the original engine.

    This exercises the ``else`` branch in FeatureEngine.compute() — the branch
    that appends to pre-existing histories rather than calling _seed_histories().
    The existing test (test_get_state_restore_state_produces_identical_features)
    saves state *before* any compute() call, so histories are always empty in
    that checkpoint.  Here we call compute() first to seed the histories, save
    the state with ~23 populated entries, then verify restore fidelity.
    """
    # Feed 70 candles → 23 3m bars
    mde, fe = _feed_direct(70)

    # Call compute() to seed _bandwidth_history, _volume_history, _atr_history
    _ = _compute_features(mde, fe)

    # Save state — histories are now non-empty
    mde_state = mde.get_state()
    fe_state = fe.get_state()

    # Verify histories are non-empty in the serialised checkpoint
    assert len(json.loads(json.dumps(fe_state))["bandwidth_history"]) > 0, (
        "bandwidth_history must be non-empty after compute() to exercise the else branch"
    )

    # Restore onto fresh instances
    mde_b = MarketDataEngine()
    fe_b = FeatureEngine()
    mde_b.restore_state(mde_state)
    fe_b.restore_state(fe_state)

    # Feed one more 1-min candle to BOTH symmetrically (same approach as the
    # existing test — candle i=70 does not emit a new 3m bar, so new_bar=False)
    next_candle = _make_1m_candle(70)
    mde._apply_candle(next_candle)
    mde_b._apply_candle(next_candle)

    # Compute features from both
    feats_a = _compute_features(mde, fe)
    assert feats_a is not None, (
        "Expected non-None features: 23 3m bars is sufficient for compute()"
    )
    feats_b = _compute_features(mde_b, fe_b)
    assert feats_b is not None, (
        "Expected non-None features from restored engine"
    )

    # Assert bit-identical outputs
    assert abs(feats_a.atr_14 - feats_b.atr_14) < 1e-9, (
        f"ATR mismatch: {feats_a.atr_14} vs {feats_b.atr_14}"
    )
    assert abs(feats_a.bb_upper - feats_b.bb_upper) < 1e-9, (
        f"BB upper mismatch: {feats_a.bb_upper} vs {feats_b.bb_upper}"
    )
    assert abs(feats_a.bb_lower - feats_b.bb_lower) < 1e-9, (
        f"BB lower mismatch: {feats_a.bb_lower} vs {feats_b.bb_lower}"
    )
    assert abs(feats_a.bandwidth_percentile - feats_b.bandwidth_percentile) < 1e-9, (
        f"Bandwidth percentile mismatch: {feats_a.bandwidth_percentile} vs {feats_b.bandwidth_percentile}"
    )
    assert abs(feats_a.atr_percentile - feats_b.atr_percentile) < 1e-9, (
        f"ATR percentile mismatch: {feats_a.atr_percentile} vs {feats_b.atr_percentile}"
    )
    assert abs(feats_a.volume_percentile - feats_b.volume_percentile) < 1e-9, (
        f"Volume percentile mismatch: {feats_a.volume_percentile} vs {feats_b.volume_percentile}"
    )
