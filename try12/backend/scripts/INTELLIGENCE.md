# TradeMatrix Trading Intelligence Centre

Open [the local dashboard](http://127.0.0.1:8023/). The project launcher resumes the Centre after its private database has been initialized. To start just the Centre from the backend directory, run `./scripts/start_intelligence.ps1`. It checks for an existing instance first. Keep the project and computer running during market hours.

## Boundaries

The Centre listens only on loopback and exposes GET routes. It reads the original ledger in a read-only PostgreSQL transaction. It opens Improved and Shadow with SQLite mode=ro and query_only. Redis operations are MGET and LRANGE. The Centre uses the local health endpoint and the existing monitor, trial and shadow status endpoints. It never orders, subscribes, starts trading workers, unhalts accounts or promotes a winner.

The private database is `intelligence_data/centre.sqlite3`. Logs are in `logs/intelligence-*`. These files are local. Quote capture pauses below 5 GiB of free disk space. There is no automatic deletion. At ten-second intervals, a full 168-contract weekday can produce roughly 378,000 rows including missing quotes. Monitor disk space. Use SQLite backup when copying an active database with WAL enabled.

## Reading the pages

1. **Missed trades** groups saved skipped signals by rejection code. Gates before signal generation are counts only. The hypothetical one-lot benchmark takes the highest ranked strike or an ATM proxy. Expiry comes from an explicit selection or is inferred from available expiries and the selector's DTE rules. The first usable sampled ask within 20 seconds and a bid 15 minutes later (20-second tolerance) include the project's default slippage, brokerage and statutory model. Missing samples stay unpriced. The comparison ignores capital competition, entry restrictions and strategy-specific exits. Never add this estimate to actual P&L.
2. **Quotes** targets the nearest two active expiries and 21 strikes per side per index, rechecking the universe each minute during the session. The feed only provides top-of-book quantities. Sample time and receive time differ. Samples can repeat a cached quote. The valid flag checks bid, ask, spread, age and positive LTP. Strategy filters for liquidity and sizing run separately.
3. **Overview** compares signals from the later trial or shadow start, matched by NIFTY strategy, direction and IST minute. Ambiguous duplicates are flagged. Drawdown uses cumulative closed net from zero. Fallback P&L is a subset of total net. A fallback position can occupy a slot and change later outcomes.
4. **Entries** measures seconds from signal to recorded entry. Drift compares the fill to a sampled pre-signal ask no older than 15 seconds at signal time.
5. **Exits** uses sampled bids to estimate favourable and adverse excursions. Gross capture can exceed 100% when the sample misses the peak. A missing sample is unknown. Post-exit changes compare later bids with the exit fill before any extra costs.
6. **Health** shows current alerts plus weekday observations at 08:55, 09:05, 09:15, 09:20 and 15:35 IST. There is a two-minute observation window. The clock uses weekdays, including exchange holidays. A stopped computer cannot record a check.
7. **Daily reports** stores the first snapshot at or after 15:35 IST that weekday. Review alerts and missing checks. GET /report/YYYY-MM-DD returns the archive. GET /status returns the current view. GET /quotes/123 returns up to 200 most recent samples for token 123.
8. **Walk-forward** ranks account variants by the prior 20 eligible days' net and tests the winner over the next five, advancing five days each time. Equal net uses Original, Improved, Shadow order. Eligibility requires all five scheduled observations, at least 350 minutes with a valid quote somewhere in the universe, all three books evaluated and flat, and no current reconciliation alerts. A day may still have earlier warnings or incomplete individual contract coverage. Read the day report before interpreting results. This is an account selection experiment, with no automatic trading changes.

## Verification

From the backend directory run `python -m pytest tests/test_intelligence.py tests/test_observer.py tests/test_trio_roundtrip.py tests/test_momentum_shadow.py tests/test_forward_trial.py -q`. Fixtures use temporary storage and block live broker credentials. Historical round trips require the local archives. No sample trades are inserted into the Centre or running accounts.
