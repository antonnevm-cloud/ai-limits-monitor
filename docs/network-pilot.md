# Network diagnostics pilot (Windows)

An opt-in local collector in the existing AI Limits Monitor project. It is not started by the widget, backend, installer or autostart. No new dependencies, services, proxy, network traffic or client modifications.

## What is measured

- Read the process inventory using Toolhelp32 and the IPv4/IPv6 TCP owner tables using GetExtendedTcpTable.
- Attribute only exact known executable basenames; desktop vs CLI cannot be distinguished by basename alone. Generic host processes and unrecognized helpers are excluded.
- Count observed TCP states, process counts and remote scopes: loopback, nonloopback or no remote. Nonloopback does NOT mean a public address or a direct internet connection.
- Mark missing tables as unknown (null), not zero. A changed process identity during sampling makes the result partial; the two snapshots reduce but cannot eliminate PID reuse races.
- Persist only aggregates and UTC timestamps into a dedicated SQLite database if an explicit path is supplied. No full IP addresses, domains, process IDs, executable paths, command lines, message contents or credentials are written.
- Sampling is bounded to 300 seconds between first and last scheduled samples (1-120 samples, interval 2-60 seconds). It is not continuous incident logging and can miss short-lived connections.

## Usage from a source checkout

Run a single snapshot without writing data:

    python monitor.py --network-pilot

Collect five snapshots in a separate database (parent directory must already exist):

    python monitor.py --network-pilot --samples 5 --interval 3 --db network-pilot.sqlite3

Read existing history without modifying it:

    python monitor.py --network-pilot --report --db network-pilot.sqlite3

Exit code 0 means all snapshots completed without detected gaps; 2 means at least one partial/unavailable observation. The dedicated database is checked with SQLite application_id and user_version; existing non-pilot databases are rejected.

## Tests

    python -m pytest -q tests/test_network_diagnostics.py

The standalone tests use no GUI dependencies. On an interpreter without PySide6, the repository's global conftest requires GUI imports; the isolated pilot tests can be run with:

    python -m pytest -q --noconftest tests/test_network_diagnostics.py

## Explicit exclusions and next steps

The pilot cannot establish the provider-visible exit IP, prove a VPN/proxy is in use, infer provider availability, identify the cause of a disconnection, count requests/tokens, or guarantee account safety. It does not inspect payloads, credentials, TLS, DNS or browser fingerprints; it makes no calls to model services or external diagnostic endpoints. An established TCP connection is not proof of a successful request.

Potential next steps after evaluating coverage: correlate sanitized local error events, sample duration/coverage and observed TCP state transitions; add opt-in background collection, retention and a read-only UI/API. No publication or deployment is part of this pilot.

## Extended pilot: optional in-process collector

The existing BackendService (both the local widget collector and the separate backend)
owns the optional worker. Open **Сеть** from the Windows tray menu to enable it.
The setting is stored in the application's data directory in network-monitor.json.
Default is off; absence, malformed content, and non-boolean enable values do not
enable collection. Interval defaults to 30 seconds (15-300 seconds supported).
The worker checks the setting before sampling; disabling it does not interrupt
an already-running local read. A per-directory Windows file lock prevents two
writers. No extra service, startup entry, proxy, driver, or listener is installed.

network-history.sqlite3 is separate from usage.db and from the original short pilot.
Raw aggregate samples and normalized diagnostic events are retained for 30 days;
hourly TCP count aggregates for 365 days. Unknown IPv4/IPv6 readings do not contribute
to the mean. History is available in the Network window and via GET /v1/network on
the existing loopback API when the backend is running. The existing Host/Origin
checks apply. The endpoint reads stored data, not live logs or provider endpoints.

Recognized log sources: Claude Desktop technical main.log, the Codex technical
logs_2.sqlite database (selected WARN/ERROR transport and retry targets only), and
Antigravity main.log. No conversation logs, Claude Code session files, credentials
or authentication stores are scanned. Grok uses the bounded technical unified.jsonl
log, ignoring its context fields. Claude Code coverage is currently not configured. Text reads are limited to a 1 MiB tail, incident scans to a bounded
window, and coverage/staleness/truncation is shown explicitly. Incident scans run
every five minutes for the preceding hour while enabled. Repeated overlapping
scans are deduplicated by normalized time, source, severity and category; repeated
identical events within a scan are counted, not interpreted as separate outages.
Temporal correlations within 60 seconds of a sampled TCP observation are evidence
of timing only, not proven causal relationships.

The explicit local diagnostic button reads Windows route, interface, DNS server
counts, proxy configuration flags and TCP aggregates; no external DNS requests,
HTTP probes or account credentials are involved. It cannot establish a provider's
view of an agent's source IP, or verify provider availability.

The existing short pilot CLI remains available. Read selected logs on demand
without changing source files or enabling the worker:

    python monitor.py --network-incidents --hours 24 --db network-pilot.sqlite3

The production data directory is not changed by development smoke tests. Test
fixtures and the isolated pilot directories are used for validation. No guarantees
about account safety or provider anti-fraud behavior are made.
