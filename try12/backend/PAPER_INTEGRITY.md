# PAPER integrity checks

## Operational evidence

- Check the timestamps in `/health` under `study_iv_last_attempt`. An old successful observation does not prove the current feed is fresh. The ATM calculation uses the active nearest expiry, the individual strike and side, a valid midpoint or LTP and the existing chain model. The maximum tick age is 120 seconds. Volatility is in percent. Closing ATM IV requires both legs at the closing strike in the last five minutes. Missing observations remain missing.
- A feed renewal is an attempt. Only accepted delivery restores the stream. The observed interval begins at the last good receipt when known. Silence alone cannot distinguish a quiet contract from a network fault.
- `chart_seed.loaded` counts writes. `verified_at_seed` summarizes readbacks against the requested session end. For current evidence, request `GET /health/charts?offset=0&limit=24` and advance the offset by the number returned until reaching the reported total. Recheck if the watchlist or expected minute changes between pages. A page is a sequence of individual Redis transactions. It is not an atomic session-wide snapshot.
- Check the contract, TTL in seconds, expected end, missing minutes and quality flags. Completeness means the expected grid is covered with structurally valid bars. Unflagged historical bars can lack receipt evidence. Thin options can have minutes without trades. Do not fill gaps with fabricated bars. The expected session follows the existing weekday and broker-close logic.

## Decision records

The paper workers write separate files under the backend's ignored `decision_evidence/` directory. Keep these local. Each row of `decisions` contains an ID, a JSON payload, and the SHA-256 of the exact UTF-8 payload. The files are append-only through the application. Database owners can still replace files or change triggers.

The record covers an emitted strategy signal, including an aggregator refusal. No signal means no entry snapshot. A missing health probe, quote, exchange time, or final decision is unknown. Never substitute a subsequent Study observation. Use account, run, signal and position IDs together. Raw timestamps are observations of the source clocks, with no correction implied. A code digest covers the strategy evaluation method only.

The journal is separate from the paper ledger. A crash or disk error can leave a missing record. Check logs for lost or incomplete evidence and compare journal IDs against each ledger. Monitor disk use as snapshots include candle histories. Replay does not backfill these files.

## Study reconciliation

Use the actual simulated entry and exit fills, including any partial exit, to compute gross. Subtract the ledger's brokerage and statutory charges once. The reference marks are for comparison. A one-paisa tolerance applies to both gross and net. Reconciliation checks the arithmetic of recorded costs and cannot validate the broker tariff or actual execution. Reversal labels are retrospective.

## Isolated validation record

The final targeted run passed 237 tests across the following 18 modules in 50.43 seconds. One installed ReportLab deprecation warning concerned ast.NameConstant. The installed pytest-timeout and pytest-asyncio plugins were loaded explicitly with auto-discovery disabled. Limits were 25 seconds per test using the thread method and 160 seconds for the Python test process. RuntimeWarning was treated as an error. A temporary copy contained Python sources and pytest.ini, with external socket connections blocked and broker credentials blanked. December 24 cases used fixtures.

- `tests/test_study_session.py`
- `tests/test_intraminute.py`
- `tests/test_paper_entry_health.py`
- `tests/test_feed_recovery.py`
- `tests/test_delivery_quality.py`
- `tests/test_delivery_integrity.py`
- `tests/test_dynamic_watchlist.py`
- `tests/test_option_chart_history.py`
- `tests/test_futures_renewal.py`
- `tests/test_chain_snapshots.py`
- `tests/test_costs_and_fills.py`
- `tests/test_feed_status.py`
- `tests/test_forward_trial.py`
- `tests/test_paper_integrity.py`
- `tests/test_risk_gate.py`
- `tests/test_feed_best_five.py`
- `tests/test_ohlc_gap_fill.py`
- `tests/test_history_health.py`

The installed TypeScript compiler passed the frontend project with no emit and incremental compilation disabled. Installed ESLint passed app/study/SessionReview.tsx. Neither a running browser nor a connected market session was tested.
