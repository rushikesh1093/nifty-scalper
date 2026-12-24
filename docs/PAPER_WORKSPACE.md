# TradeMatrix Paper Workspace

From the project root in PowerShell, run `.\start.ps1` and open [Workspace](http://127.0.0.1:3000/workspace). The same command resumes automatic recovery after maintenance. Run it before 08:55 IST for the scheduled checks. Keep Windows awake and connected until the reports finish. Closing the browser leaves workers running.

## Daily checks

Expand **System** to see services, process IDs, start counts and database availability. Check the broker session and feed in the status bar, then open **All accounts → Health** for quote coverage and worker cycles during market hours. Ready means the local endpoints passed their probes. Data freshness, risk limits and market hours still govern paper entries.

- **All accounts** shows the shared comparison from the later trial or shadow start. This includes missed trades, quotes, entries, exits, daily reports and validation.
- **Trade audit** retains the original two-account monitor and its earlier start date.
- **Improved vs original** includes the CSV export.
- **Momentum fallback** lists the shadow's additional strike attempts.
- **Strategy Lab** runs separate offline research. Its two-account studies cover Original and Improved. The three-account forward comparison lives under All accounts.

## Operation

- `.\start.ps1 -StatusOnly` reads the last supervisor heartbeat without starting workers.
- `.\start.ps1 -PauseRecovery` prevents replacement launches before planned maintenance. Wait until System shows recovery paused. This leaves workers and paper trading active. It is not a trading halt.
- `.\start.ps1` checks the local database ports and starts a uniquely matching installed PostgreSQL and Redis or Memurai Windows service if stopped. Starting a stopped service can require Windows service permissions. The launcher does not install databases or change startup policies.
- The supervisor checks roughly every 15 seconds. A missing process gets up to three launch attempts in a rolling 15 minutes with a minimum 30-second interval. A hung listener, unknown port owner, missing comparison ledger or paused strategy requires review. The supervisor never kills a process, resets risk controls or creates replacement trial ledgers. A manually stopped worker can be relaunched unless recovery is paused. If the supervisor itself exits, rerun the launcher.
- Check `try12/backend/logs/workspace.json` and supervisor or workspace logs for diagnostics. An existing component retains its previous logs. The launcher requires the installed frontend dependencies and backend requirements including psutil.

## Architecture

The browser uses the Next.js dashboard on loopback port 3000. It routes the REST API, WebSockets and research requests internally. Original (8000), Improved (8018) and Shadow (8022) keep their independent trading runtimes and stores. Workspace embeds local views from existing templates. When the research ports are free at startup, one service hosts Monitor (8020), Strategy Lab (8021) and Intelligence (8023). Separate, short-lived Python processes execute offline jobs with isolated settings. Running legacy services are adopted in place. An exclusive local bind on 8024 prevents duplicate supervisors. The launcher does not register a scheduled task.

For coverage run the following from the backend folder.

```powershell
python -m pytest tests/test_workspace.py tests/test_workspace_server.py tests/test_forward_pipeline.py tests/test_trio_roundtrip.py tests/test_forward_trial.py tests/test_momentum_shadow.py tests/test_intelligence.py tests/test_observer.py tests/test_strategy_lab.py -q
```
