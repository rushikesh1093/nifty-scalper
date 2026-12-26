# TradeMatrix

**Paper trading and market replay for NIFTY and BANKNIFTY options**

TradeMatrix records market data from Angel One, builds candles, and simulates options trades. Use the dashboard to compare three paper accounts, inspect the quotes behind a fill, and replay a session when the results disagree.

[Paper workspace](docs/PAPER_WORKSPACE.md) · [Clock checks](docs/PAPER_CLOCK_MONITORING.md) · [History recovery](docs/HISTORY_RECOVERY.md) · [Research evidence](docs/EVIDENCE_GATES.md)

> [!IMPORTANT]
> Paper mode simulates orders. Starting the workspace can still connect to the broker, consume historical API quota, and write local data. Keep credentials and trading records private. Simulated results do not establish profitability or live-trading readiness.

## Compare the paper accounts

| Account | What it records | What to inspect |
| --- | --- | --- |
| **Original** | The baseline strategy decisions, paper positions and fills | Signal timing, entry checks, exit reasons and costs |
| **Improved** | A separate forward trial with its own ledger | Missed trades and differences in strike selection or execution |
| **Shadow** | Experimental alternatives recorded alongside the comparison | EMA RSI 0.50-delta selection and afternoon profit-protection scenarios |

Open **Workspace → All accounts** to compare the shared observation period. Start with the same signal and timestamp across accounts. Check the available bid, ask and quote age before attributing a difference in P&L to the strategy. **Strategy Lab** runs separate offline studies.

## How data moves

```mermaid
flowchart LR
    A[Angel One SmartAPI] --> B[WebSocket feed]
    A --> C[Historical candles]
    B --> D[Timestamp and delivery checks]
    D --> E[(PostgreSQL)]
    D --> F[(Redis)]
    C --> G[History budget and gap recovery]
    G --> F
    E --> H[Replay and research]
    F --> I[Paper strategies and risk checks]
    I --> J[Paper ledgers]
    J --> K[TradeMatrix dashboard]
    H --> K
```

The feed tracks exchange timestamps and local receipt times. An interruption can leave a candle incomplete even when its minute exists. The history loader checks for missing bars and shares a per-client request budget with research backfills. The futures monitor renews active NIFTY and BANKNIFTY mappings and updates subscriptions when a contract rolls over.

## Start a configured workspace

On Windows, run the launcher from the repository root in PowerShell. For a new checkout, complete [first-time setup](#first-time-setup) first.

```powershell
.\start.ps1
```

Open [TradeMatrix](http://127.0.0.1:3000/) or go directly to the [workspace](http://127.0.0.1:3000/workspace). The launcher can start stopped local database services and resume worker recovery. Closing the browser leaves the workers running.

| Local endpoint | Purpose |
| --- | --- |
| [Dashboard](http://127.0.0.1:3000/) | Market charts, paper positions and activity |
| [Workspace](http://127.0.0.1:3000/workspace) | Account comparison, system health, alerts and reports |
| [Backend health](http://127.0.0.1:8000/health) | Broker session, chart refresh, clock, feed delivery and history budget |
| [Entry health](http://127.0.0.1:8000/health/entry) | Current data-quality decision and blocking reason |

Run `.\start.ps1 -StatusOnly` to inspect an existing supervisor. For worker ports, recovery limits and maintenance, see the [workspace guide](docs/PAPER_WORKSPACE.md).

## First-time setup

The Windows workspace uses Python 3.12, Node.js with npm, PostgreSQL and Redis or Memurai. The launcher checks local ports `5432` and `6379`. Use a dedicated paper database and keep the services on loopback.

1. **Prepare the dependencies.** From the repository root, use a dedicated Python environment and the frontend lockfile.

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r try12/backend/requirements-dev.txt
   npm ci --prefix try12/frontend
   ```

2. **Configure the backend.** On a fresh checkout, copy [the environment template](try12/backend/.env.example) to `try12/backend/.env`. Supply local database settings and your own Angel One market-data credentials. Preserve any existing configuration. Never commit secrets, session tokens, logs or ledgers.
3. **Prepare the schema.** Create the configured paper database. Verify the database target before running migrations. From `try12/backend`, run `python -m alembic upgrade head` for a new database.
4. **Enroll the history budget.** Follow [first use and recovery](docs/HISTORY_RECOVERY.md) before starting historical requests. All producers for the same broker client must share Redis and the same durable checkpoint on one host. Enrollment requires verified inactivity.
5. **Check the comparison ledgers.** The supervisor expects `forward_data/comparison.sqlite3` and `shadow_data/momentum.sqlite3` under `try12/backend`. It leaves a worker offline when its ledger is missing. Verify the intended account history before restoring a ledger.

## Paper-session checklist

All times are India Standard Time. Check the exchange calendar separately because the weekday scheduler also runs on holidays.

| When | Check |
| --- | --- |
| Before 08:30 | Start the workspace. Confirm paper mode, database connectivity and the broker session. |
| From 08:30 | Verify both futures tokens match the nearest active NFO contracts. Renewal runs every minute on weekdays until 15:30. |
| 08:45, 09:00 and 09:10 | Review each scheduled clock observation in the Intelligence system audit. |
| After 09:15 | Confirm fresh spot, futures, VIX and option quotes. Check `clock.readiness` and `entry_block` in backend health. Qualification requires three healthy probes spanning at least 55 seconds. |
| After close | Review missed signals, data gaps, fill evidence and the daily validation report before comparing account results. |

### Reading health signals

The standard watchlist covers **168 option contracts** when all strikes are available. Each of two indices has two expiries, 21 strikes around the at-the-money strike and two option types (calls and puts). The selected contracts can change as the market moves. Check the current watchlist before comparing sessions.

- **Charts are visible while refresh is running.** Cached candles can appear immediately. Check `chart_seed.session`, `loaded`, `total`, `pending` and `failed`. A finished refresh can still contain gaps. Inspect timestamps for the session under review.
- **Services are ready but entries are blocked.** Check the market session, feed freshness, clock qualification and risk controls. A reconnect restarts qualification. See [clock monitoring](docs/PAPER_CLOCK_MONITORING.md).
- **History is paused or requires recovery.** Preserve the Redis state and `try12/backend/history-checkpoints.sqlite3`. Follow the [recovery guide](docs/HISTORY_RECOVERY.md) before resuming requests.
- **The comparison shows saved ledgers.** Check worker heartbeats under **System**. Saved rows document previous activity and cannot establish current worker health.

## Run focused regression tests

From `try12/backend` with the development dependencies available, run the following checks using temporary databases and mocked inputs.

```powershell
python -m pytest -q tests/test_futures_renewal.py tests/test_dynamic_watchlist.py tests/test_clock_readiness.py tests/test_feed_recovery.py tests/test_paper_entry_health.py tests/test_history_health.py
```

These tests exercise renewal, rollover, feed recovery and paper-entry safeguards. Market-session delivery and execution quality require separate observation.

## Explore the repository

| Path | Contents |
| --- | --- |
| [Backend](try12/backend/app/) | FastAPI endpoints, market data, strategies, risk controls and replay |
| [Workers](try12/backend/scripts/) | Workspace supervisor, comparison accounts, monitoring and research tools |
| [Frontend](try12/frontend/) | Next.js dashboard and charts |
| [Tests](try12/backend/tests/) | Regression tests and fixtures |
| [Research](research/) | Historical data and analysis tools |
| [Documentation](docs/) | Operating guides, validation methods and audit reports |

## License and author

[MIT License](LICENSE) · [Rushikesh Taidalwar](https://github.com/rushikesh1093)
