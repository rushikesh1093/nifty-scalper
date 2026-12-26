# Paper execution audit | 20 December 2026

Isolated branch `codex/audit-hardening` based on `ffaab89`. No service cutover, broker calls for testing, migrations, account resets or parameter edits. Strategy source and core settings are unchanged. Data admission and paper fills can change if this branch is deployed.

## What changed

| Phase | Change | How to check |
|---|---|---|
| 1 | Forward trio checks the last completed minute before strategy dispatch and again under the entry lock. Receipt and exchange clocks determine quote age. Stale VIX is rejected when a quote is present. | Simulate a 40-minute delay for each strategy and each account, a 65-second selection delay, stale VIX and a halt while waiting. Check for zero positions and explicit decisions. |
| 2 | Late and invalid packets cannot replace a newer bucket. Raw ticks are retained for investigation. OHLCV and session checks cover warm-up, seed and gap-fill paths. Duplicate bar times count once. | Replay a late tick from the previous minute, an impossible open, an invalid seed and a duplicate. Inspect writer and quote rejection counters. |
| 3 | Redis updates the price and tick together. Monitored stops and plan exits can carry the triggering snapshot into the close. The trio caps SL rebound fills and rounds model prices to the tick grid. Entry and exit snapshots are stored in sizing_detail. | Confirm exact bid/ask, clock, quantity, tick rounding and gap behavior. Displayed depth is evidence only. Missing or thin depth does not block emergency exits. |
| 4 | Orderly stop drains pending batches. The writer stages candles, retries pre-commit failures, publishes after commit and stops on ambiguous commits. Failed daily restore pauses entries pending recovery. | Test retry, orderly stop, uncertain commit, recovery and guards under lock. Reconcile raw ticks before restarting after an uncertain commit. |
| 5 | The historical reader excludes invalid observations without changing sources. New option aggregation keeps coherent LTP and sides. The scanner reports mutually exclusive reasons. | Run the read-only quality command below. Preserve all raw data. Previously exported minute files cannot prove same-packet provenance. |
| 6 | Intelligence compares a rolling target universe against NFO messages sent on the current socket and valid cached quotes. | Inspect missing and unpriced token IDs on the System audit tab. Sending a subscription does not prove broker acceptance. No automatic subscription edits or extra REST polling. |
| 7 | New signals and positions link both ways in one transaction. Duplicate and inconsistent links are flagged. The first missing morning minute is recorded for Afternoon Continuation. Private caches clear expired data. | Exercise isolated stores, same-key cache writes, recovery, missing minutes and decision records. Shared market data and primary control dependencies remain intentional. |
| 8 | Intelligence Centre has a read-only System audit tab covering data delivery, account reconciliation, fill evidence and decisions. A failed scheduled observation excludes the day from walk-forward eligibility. | Exercise all tabs with offline data, temporary HTTP listeners and separate historical ledgers. No actions place orders. |

## Reproduction

Run in an isolated checkout from try12/backend with the existing test dependencies and local historical fixtures. The application must not be started for these checks.

```powershell
python -B -m pytest -p no:cacheprovider tests -q
python -B -m pytest -p no:cacheprovider tests/historical_session.py -q
python -B -m app.research.quality backups/options_archive.db
```

Historical fixtures include the local NIFTY and option SQLite archives, December replay exports under logs, frozen research windows under research, and archived backtest runs. They are excluded from the code change. The explicit session test writes reports only to the isolated logs directory. It uses 375 clock steps per session and skips missing market observations. The December tick variant uses recorded ticks during the holding window, sampled at one-second resolution. Minute snapshots assume two seconds of age. Controlled fault probes and Afternoon Continuation scenarios are test inputs only.

## Evidence

- Full backend discovery initially returned 1,470 passes, 17 skipped for absent fixtures and one timeout. The three fixture-dependent modules passed all 41 cases once local exports were supplied. The startup harness had incorrectly classified a valid one-lot configuration as invalid, so the child started serving. It now verifies valid one-lot startup and rejection of a contradictory display amount. All 22 startup, lifespan and preflight cases passed on rerun. These are separate runs with overlap.
- A separate PostgreSQL 18 instance accepted eight raw ticks. A repeated bucket replaced all OHLC values consistently and an earlier tick left the next candle untouched. Three cache publications were observed with a mocked Redis sink. The temporary server was stopped. Redis transaction checks use a test double.
- Chrome rendered all nine tabs using local test data at widths 390 and 1350. The subscription gap and depth indicators appeared. No live browser session or broker socket was used.
- Archive scan found 610,643 eligible observations among 657,394. Exclusions were 7,308 outside regular sessions, 37,800 crossed, 745 malformed and 898 expired. NIFTY alone retained 307,291. The historical candle loader retained 725 sessions, including 58 with at least one missing minute and 21 without opening VIX. The loader reports 797 missing minute slots in retained sessions. No data was backfilled.

## Release limits

Keep this branch separate until a planned cutover. Forward results after activation would need a separate version boundary. Compare open-market quote age, NTP clock offsets, broker coverage after strike moves, DB commit delay and reconnects on an isolated feed before deployment. Contract depth, broker settlement and live execution are unverified. A power loss can still lose queued data. No disk-backed spool was added. Absent VIX retains the existing optional behavior. Historical cross-source disagreement remains unresolved. Replays verify lifecycle and arithmetic, not profitability.

## Session replay reconciliation

All 12 reports reconciled. After the app update, 72 selected tests passed, including the four outstanding sessions. Amounts below include modeled fees.

| Session | Account | Spot minutes | Option minutes | Entry source | Exit source | Reason | Net INR |
|---|---|---:|---:|---|---|---|---:|
| 2026-10-14 minutes | Original | 361 | 219 | ASK | BID | TARGET | 3187.77 |
| 2026-10-14 minutes | Shadow | 361 | 219 | ASK | BID | TARGET | 3187.77 |
| 2026-10-14 minutes | Improved | 361 | 219 | ASK | BID | TARGET | 3187.77 |
| 2026-10-16 minutes | Original | 361 | 206 | ASK | LAST_KNOWN | ST_FLIP_STALE | 2239.16 |
| 2026-10-16 minutes | Shadow | 361 | 206 | ASK | LAST_KNOWN | ST_FLIP_STALE | 2239.16 |
| 2026-10-16 minutes | Improved | 361 | 206 | ASK | LAST_KNOWN | ST_FLIP_STALE | 2239.16 |
| 2026-12-16 minutes | Original | 375 | 375 | ASK | BID | SL | -314.14 |
| 2026-12-16 minutes | Shadow | 375 | 375 | ASK | BID | SL | -314.14 |
| 2026-12-16 ticks | Original | 375 | 375 | ASK | LTP_GAP | SL | -138.81 |
| 2026-12-16 ticks | Shadow | 375 | 375 | ASK | LTP_GAP | SL | -138.81 |
| 2026-12-16 ticks | Improved | 375 | 375 | ASK | LTP_GAP | SL | -138.81 |
| 2026-12-16 minutes | Improved | 375 | 375 | ASK | BID | SL | -314.14 |

October 16 uses a stale last-known exit and has no demonstrated executable bid at that instant. The December 16 replay under the existing trio rules can advance the stop to entry after a favorable premium move. The historical paper ledger recorded a later loss of INR 1,261.15. Neither replay supersedes it.
