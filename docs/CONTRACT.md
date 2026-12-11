# UID Survival Radar — module contract (build phase 1)

Python 3.10+, **stdlib only** (no pip dependencies). Package: `src/uid_radar/`.
Run CLI: `PYTHONPATH=src python3 -m uid_radar ...`. Tests: `PYTHONPATH=src python3 -m unittest discover -s tests -v`.

## Verified data source (2026-12-11 live probe)
Primary: `https://api.metagraph.sh/api/v1` — free, no API key, envelope `{ok, schema_version, data, meta}`.
- `GET /subnets/{netuid}/metagraph` → data: {netuid, neuron_count, captured_at, block_number, neurons:[{uid, hotkey, coldkey, active, validator_permit, rank, trust, validator_trust, consensus, incentive, dividends, emission_tao, stake_tao, registered_at_block, is_immunity_period, axon, is_burn_uid}]}
- `GET /subnets/{netuid}/hyperparameters` → data.hyperparameters: {immunity_period, tempo, max_validators, min_burn_tao, max_burn_tao, burn_half_life, burn_increase_mult, target_regs_per_interval, max_regs_per_block, registration_allowed, activity_cutoff, ...}, data.block_number
- `GET /subnets/{netuid}/burn` → current registration burn (TAO) — verify shape live
- `GET /subnets/{netuid}/burn/history` → data: {current_burn_tao, change_tao, change_pct, points:[{observed_at, burn_tao}]}
- `GET /subnets/{netuid}/deregistrations` → recent deregistration events (uid-reuse derivation)
- `GET /subnets/{netuid}/neurons/{uid}` → single neuron
TaoStats new API requires a key (401 without) → optional adapter only, env `TAOSTATS_API_KEY`, never required.
Block time assumption: 12s/block (state it wherever converted).

## models.py (data layer owner)
Dataclasses: `Neuron`, `Hyperparams`, `SubnetSnapshot` (netuid, block_number, captured_at, neurons, hyperparams, burn_tao), `BurnPoint`.
`Neuron` fields mirror API above. `SubnetSnapshot.neuron(uid)`, `.by_hotkey(hotkey)`.

## data.py (data layer owner)
- `class RadarDataError(Exception)`
- `class MetagraphedClient(base_url="https://api.metagraph.sh/api/v1", cache_dir=None, timeout=20, offline_fixture_dir=None)`
  - `.snapshot(netuid) -> SubnetSnapshot` (metagraph + hyperparameters + burn, cached to disk JSON with TTL 120s when cache_dir set)
  - `.burn_history(netuid) -> list[BurnPoint]`
  - `.deregistrations(netuid) -> dict` (raw data payload)
  - Offline mode: if `offline_fixture_dir` set, read `fixtures/sn{netuid}_snapshot.json` etc. instead of network.
  - Retries: 2 retries w/ backoff on 5xx/network; raise RadarDataError with clear message otherwise. Send a descriptive User-Agent.
- `save_fixture(snapshot, path)` / `load_fixture(path) -> SubnetSnapshot` (JSON round-trip).

## risk.py (risk engine owner) — pure functions, no I/O
Mechanism model (document assumptions in docstrings):
- A subnet holds at most `max_uids` (default 256) neurons. When full, a new burned registration prunes the eligible neuron with the lowest incentive. Eligible = not in immunity period, not the burn UID. (Validators compete on dividends, miners on incentive; engine ranks miners among miners and flags validator_permit separately — document this simplification honestly.)
- `immunity_remaining_blocks(neuron, hyperparams, current_block) -> int` (max(0, registered_at_block + immunity_period - current_block))
- `blocks_to_seconds(blocks) -> float` (12s)
- `@dataclass RiskReport`: netuid, uid, hotkey, level ("SAFE"|"WATCH"|"DANGER"|"CRITICAL"|"IMMUNE"), incentive, incentive_rank_from_bottom (1 = next to be pruned among eligible), eligible_count, danger_zone_size, safety_margin (incentive minus danger-line incentive), immunity_blocks_left, immunity_eta_hours, percentile, reasons: list[str]
- `assess_uid(snapshot, uid, danger_zone=16) -> RiskReport`
  - IMMUNE if immunity left > 0 (still report countdown + projected rank after immunity).
  - CRITICAL: eligible and rank_from_bottom <= 3. DANGER: <= danger_zone. WATCH: <= 2*danger_zone or incentive == 0. Else SAFE.
  - Ties at incentive 0: order by registered_at_block ascending (oldest pruned first — state assumption), then uid.
- `danger_zone(snapshot, size=16) -> list[RiskReport]` sorted most-at-risk first.
- `what_if(snapshot, uid, target_level="SAFE") -> dict`: {current_incentive, needed_incentive, delta, needed_rank_from_bottom, explanation} — incentive needed to exit danger zone / reach SAFE.
- `registration_window(burn_points, current_burn) -> dict`: {current, min_7d, max_7d, median_7d, percentile_of_current, trend ("rising"|"falling"|"flat"), advice str}. Handle short/flat series (e.g. pinned at min_burn) gracefully.
- `subnet_pressure(snapshot, deregistrations_payload=None) -> dict`: {neuron_count, max_uids, is_full, zero_incentive_eligible, immune_count, recent_deregistrations (if payload), churn_note}.

## cli.py + __main__.py (CLI owner)
argparse subcommands (all support `--json` and `--offline fixtures/`):
- `check --netuid N (--uid U | --hotkey H) [--danger-zone 16]` → risk card; exit 2 if DANGER/CRITICAL, 1 if WATCH, 0 else.
- `danger --netuid N [--top 16]` → table of most-at-risk UIDs.
- `cost --netuid N` → burn now + history stats + window advice.
- `watch --file watchlist.json` → checks each {netuid, uid|hotkey, label}; summary + worst exit code. Example file in examples/.
- `whatif --netuid N --uid U` → needed incentive.
Human output: compact aligned tables, no color codes by default (`--color` optional). Errors → stderr + exit 3.

## alerts.py (CLI owner)
- `build_alert(report: RiskReport, channel="generic") -> dict` webhook/Telegram-shaped payload (never sends; `radar watch --alert-file out.json` writes payloads for DANGER+).

## web/index.html (CLI owner)
Single static page, zero build, no external CDN. Loads `../fixtures/sn64_snapshot.json`-style demo data OR a `data.json` generated by `radar export --netuid N --out web/data.json` (add `export` subcommand). Shows risk cards for danger zone, burn cost, immunity countdowns. Must render from file:// with embedded sample fallback if fetch fails.

## Rules for all builders
- Original code only; no copying competitor projects. No wallet/signing/keys. No paid services.
- Each builder writes only inside its owned files + its own tests file; do not edit other modules.
- Docstrings explain mechanism assumptions honestly (judges read code).
