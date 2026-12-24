# TradeMatrix Paper Monitor

Open [Overview](http://127.0.0.1:8020/) to compare the two paper accounts from the trial start time. The monitor reads the current service on port 8000 and the trial on 8018. It cannot submit orders, change stops, resume a halted account or restart either worker.

## During a market session

1. Check the last update time, both evaluation counts and the last cycle on Overview. A stale snapshot cannot establish that trading is working.
2. Open System. Check candle gaps and fresh two-sided quotes separately from the number of contracts in the instrument master. Weekday time checks can include exchange holidays.
3. If neither account entered, use Signal history to distinguish absent signals from rejected contracts, risk limits and occupied positions. For an entry, follow the selected contract through the fill, trailing events and exit. Check costs in Analytics.
4. Review Comparison for unmatched trades. Matching uses strategy, direction and IST minute. Ambiguous matches are excluded. A trial-only position can consume capacity for later signals.

Missing bid samples can understate favorable and adverse excursions. Missed trades use spot replay estimates. Research scenarios use hypothetical option prices. Neither is realized P&L. The 100-closed-trade checkpoint per account is for review only. It triggers no strategy changes.

## Reports and recovery

Download [today's audit](http://127.0.0.1:8020/today) or the [current snapshot](http://127.0.0.1:8020/status). While running, the monitor saves weekday reports from 15:40 IST and can refresh them until 16:00. Find them in Reports or under `backend/observer_data/report-YYYY-MM-DD.json`. Keep the files local because they contain trade records.

If the monitor is offline, run the following from the backend directory with the project's Python environment active. This checks for an existing monitor before starting one. Check `logs/observer-*.err.log` if startup fails.

~~~powershell
.\scripts\start_observer.ps1
~~~

Run the isolated monitor tests from the same directory with `python -m pytest tests/test_observer.py -q`. Leave the trading workers running.
