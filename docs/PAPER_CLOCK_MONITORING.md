# Paper clock monitoring

The primary backend starts a read-only Windows Time probe before broker initialization.
It uses the local service status. It never sets the time or contacts an NTP peer directly.
The backend must be running to capture checks. All slot times are IST on weekdays.
The schedule does not account for exchange holidays.

## Reading a session

1. In the Intelligence system audit, check the first reading in each of the 08:45,
   09:00 and 09:10 minutes. Missing checks stay marked as missed. Inspect the
   clock journal for later observations. A missed slot prevents a clean daily
   validation report when the daily summary is available.
2. After 09:15, check the primary health response. The `clock.readiness` field
   describes clock and delivery qualification. Use `entry_block` for the combined
   data decision. The primary and trial still run their ordinary trading controls.
   Pre-market checks cannot grant entry. The trial reads the primary decision
   again at entry. Monitoring does not pause protective exits.
3. A clock warning, delivery outage or reconnect restarts qualification. Three
   healthy probes are required, normally 30 seconds apart, spanning at least
   55 seconds. Probes under 20 seconds apart cannot advance the count. A gap
   over 45 seconds invalidates qualification. A restart requires new observations.
4. Review the daily report under `integrity.clock_monitoring`. Durations estimate
   time in the last observed clock and delivery state. Other checks, including
   capital and risk controls, are excluded. The report does not interpolate
   across process restarts, large observation gaps or large wall-clock changes.
   Use the separate incident evidence for short outages between probes.

## Evidence

The backend appends to `LOG_DIR/clock/YYYY-MM-DD.jsonl` from 08:45 through
15:31. A later startup can restore that day's summary. Each line includes a
process identifier, observation time, host sync evidence, rolling 60-second
tick counts, required-stream evidence and qualification state. Overlapping
windows must not be summed as unique tick counts.

Positive lead means exchange time is ahead of receipt time. Per-stream lead
statistics use up to the first 256 timestamped packets per second. Counts
cover all packets. The host status cannot establish which remote clock is
accurate. No packet timestamps are adjusted.

The monitor logs transitions locally. A disabled or unwritable log directory
raises a journal warning and subsequent samples retry. Missing records cannot
be reconstructed from a later healthy reading. Preserve the files for review.
No automatic deletion or system configuration changes are performed.
