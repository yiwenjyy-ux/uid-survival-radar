# UID Survival Radar

**Deregistration-risk early warning for Bittensor miners.**
Know how long your UID can survive, how much incentive keeps it safe, and when
registration is cheapest — before the chain prunes you.

> Built for the **2026 Bittensor Global Hackathon, Track 2 (Developer Tools &
> Infrastructure)**. Read-only by design: no wallet, no signing, no custody,
> no API key required. Python 3.10+, zero dependencies.

---

## The problem

Registering on a Bittensor subnet burns TAO. That burn is dynamic, and the
slot you buy is not permanent:

- Every subnet holds a bounded number of UIDs (typically 256). Once a subnet
  is full, **each new burned registration prunes an existing neuron** — the
  eligible one with the lowest incentive.
- New neurons are protected by an **immunity period** (a subnet hyperparameter,
  e.g. 5,000 blocks on SN64). The day immunity expires, a low-incentive miner
  can be deregistered by the next registrant, losing the UID and the
  registration burn with it.
- Registration cost itself moves: the burn price adjusts with registration
  demand (half-life decay, multiplicative increases), so *when* you register
  can matter as much as *whether* you register.

Existing explorers and dashboards show the metagraph as it is — rankings,
stake, emissions — mostly from a staker/investor point of view. None of them
answer the miner's survival questions:

1. **Am I about to be pruned?** Where do I sit in the deregistration queue?
2. **How long is my immunity, exactly?** In blocks and in hours?
3. **How much incentive do I need** to leave the danger zone?
4. **Is now a cheap time to (re)register**, or should I wait for the burn to decay?

UID Survival Radar answers all four, per UID, from live chain data.

## What it does

| Command | Question it answers |
|---|---|
| `radar check --netuid 64 --uid 21` | Risk level (IMMUNE / SAFE / WATCH / DANGER / CRITICAL), position in the pruning queue, immunity countdown, safety margin |
| `radar danger --netuid 64` | The most-at-risk UIDs on a subnet right now |
| `radar whatif --netuid 64 --uid 21` | Exact incentive needed to exit the danger zone / reach SAFE |
| `radar cost --netuid 64` | Current registration burn, 7-day range/median/percentile, trend, and a register-now-or-wait recommendation |
| `radar watch --file watchlist.json` | Monitor many UIDs across subnets; CI-friendly exit codes; alert payloads (webhook/Telegram-shaped) for DANGER+ |
| `radar export --netuid 64 --out web/data.json` | Feed the static dashboard |

Every command supports `--json` for scripting and `--offline fixtures/` for
deterministic replay without network (used by the test-suite and the demo).

Example (live SN64 data, December 2026 — most of the subnet earns zero
incentive, so queue position is decided by registration age among the
zero-incentive eligible set):

```text
$ radar check --netuid 64 --uid 66        # real output, block 9,698,013
UID Survival Radar - SN64 UID 66  [DANGER]
  Hotkey        5CCzhyifft...CLGxov
  Incentive     0  (percentile 3.1)
  Rank          #9 from bottom of 255 eligible  (danger zone: bottom 16)
  Safety margin +0 vs danger-line incentive
  Immunity      expired - eligible for pruning
  Snapshot      block 9,698,013
  Reasons:
    - Rank #9 from the bottom of 255 eligible UIDs: 8 eligible UID(s) would
      be pruned before this one at the current ordering.
    - Inside the danger zone (bottom 16 eligible UIDs).
    - 240 of 255 eligible UIDs earn zero incentive. Among zero-incentive ties
      the oldest registration is pruned first, so survival here is decided
      by registration age until this UID earns a positive incentive.
    - Subnet is full (256/256 UIDs), so each new registration prunes the
      bottom eligible UID.
    - The snapshot marks this neuron inactive; an inactive miner typically
      earns no incentive, so check that it is serving.
  Next          uid-radar whatif --netuid 64 --uid 66
# exit code 2 — wire it into cron/CI and get paged before deregistration
```

## How the risk model works

The engine is a transparent, documented model of the subnet pruning
mechanism — every assumption is stated in code docstrings, not hidden:

- **Eligibility**: a neuron can be pruned only after its immunity period
  (`registered_at_block + immunity_period <= current_block`) and if it is not
  the subnet's burn UID.
- **Pruning order**: eligible neurons ranked by incentive ascending; ties
  (very common at exactly 0) broken by registration block ascending, then UID.
  Position #1 is pruned by the next registration on a full subnet.
- **Levels**: `IMMUNE` (countdown shown, plus projected queue position after
  immunity), `CRITICAL` (queue ≤ 3), `DANGER` (inside the bottom-N danger
  zone, default 16), `WATCH` (within 2× the danger zone, or zero incentive),
  `SAFE` otherwise.
- **Safety margin**: your incentive minus the incentive at the danger-zone
  boundary — the exact gap a what-if calculation must close.
- **Registration window**: current burn vs its 7-day distribution
  (min/median/max, percentile, trend). A burn pinned at the subnet minimum is
  reported as such instead of inventing a signal.
- **Subnet pressure**: fullness, zero-incentive eligible count, immune count,
  and recent deregistration churn — how fast the queue is actually moving.

Validators (who compete on dividends) are flagged separately from miners
(who compete on incentive); the simplification is documented rather than
papered over.

## Architecture

```text
src/uid_radar/
  models.py    Dataclasses: Neuron, Hyperparams, SubnetSnapshot, BurnPoint
  data.py      Data layer: metagraphed API client (cache, retry, offline
               fixture replay), optional TaoStats adapter (env key, never required)
  risk.py      Pure-function risk engine: immunity, queue ranking, levels,
               what-if solver, registration-window analysis, subnet pressure
  cli.py       argparse CLI (check/danger/cost/watch/whatif/export), exit codes
  alerts.py    Alert payload builders (generic / webhook / Telegram shapes; never sends)
web/index.html Zero-build static dashboard (risk cards, burn cost, countdowns)
fixtures/      Real captured subnet snapshots for offline demo + tests
tests/         unittest suite (stdlib only, network-free)
docs/CONTRACT.md  Module contract and verified data-source notes
```

Design choices, deliberately boring where it counts:

- **Zero dependencies.** `PYTHONPATH=src python3 -m uid_radar check ...` runs
  anywhere Python 3.10+ does — no pip install, no venv, no build step.
- **Pure risk engine.** All scoring is deterministic functions over a snapshot,
  unit-tested with synthetic metagraphs covering every risk level, zero-tie
  ordering, immunity edges, and flat/rising/falling burn series.
- **Offline-first demo.** Real captured snapshots ship in `fixtures/`, so the
  demo and tests never depend on network weather; live mode is one flag away.
- **Scriptable.** `--json` everywhere and meaningful exit codes
  (0 safe · 1 watch · 2 danger/critical · 3 error) make it cron/CI friendly —
  a miner can gate a deployment or page themselves before deregistration.

## Bittensor integration plan

Data is read from live chain state via the public
[metagraphed API](https://api.metagraph.sh) (no key required), whose fields
are sourced from subtensor storage (`SubtensorModule.Burn`, metagraph neuron
records, subnet hyperparameters) with per-field provenance:

- `GET /api/v1/subnets/{netuid}/metagraph` — all neurons: incentive,
  dividends, emission, stake, `registered_at_block`, immunity flag, axon.
- `GET /api/v1/subnets/{netuid}/hyperparameters` — `immunity_period`,
  `tempo`, burn bounds/half-life/multiplier, `max_validators`, registration
  switches: the exact parameters that decide miner survival.
- `GET /api/v1/subnets/{netuid}/burn` + `/burn/history` — current and
  historical registration burn for cost-window analysis.
- `GET /api/v1/subnets/{netuid}/deregistrations` — recent pruning churn.

Integration roadmap within the hackathon window:

1. **Now (Checkpoint #2 prototype)**: live multi-subnet checks, danger lists,
   what-if, cost windows, watchlists, alert payloads, static dashboard,
   offline fixtures, full test suite.
2. **Next**: direct subtensor RPC read adapter (same snapshot interface) so
   the tool does not depend on any single indexer; historical risk tracking
   (record queue position over time, alert on deterioration velocity);
   validator view (dividend-based pruning exposure for validator UIDs).
3. **Final**: demo video, hosted dashboard, documentation pass, and a
   recorded real-world case study of a flagged UID's outcome.

No wallet, signing, or transaction code exists anywhere in this repository,
and none is planned: survival analysis is a read-only problem.

## Why this matters for the ecosystem

Deregistration is Bittensor's quality filter — it is supposed to recycle
slots from non-performing miners to new entrants. But a filter miners cannot
see coming mostly destroys registration capital and discourages exactly the
small, independent operators subnets say they want. Making the pruning queue,
immunity clock, and burn cycle legible:

- lets good miners defend their slot (raise incentive, time re-registration)
  instead of being silently recycled;
- makes registration timing an informed decision, smoothing burn spikes;
- gives subnet owners a churn/pressure signal for hyperparameter tuning
  (immunity period, target registrations, burn bounds).

## Quick start

```bash
git clone https://github.com/yiwenjyy-ux/uid-survival-radar
cd uid-survival-radar

# Live check (no key, no install)
PYTHONPATH=src python3 -m uid_radar check --netuid 64 --uid 21

# Who is about to be pruned on SN1?
PYTHONPATH=src python3 -m uid_radar danger --netuid 1 --top 16

# Is registration cheap right now?
PYTHONPATH=src python3 -m uid_radar cost --netuid 64

# Offline replay against captured fixtures
PYTHONPATH=src python3 -m uid_radar check --netuid 64 --uid 21 --offline fixtures/

# Tests
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Roadmap & status

- [x] Data layer verified against live chain data (multiple subnets)
- [x] Risk engine + unit tests (all levels, tie-breaking, what-if, burn windows)
- [x] CLI with JSON output and CI exit codes
- [x] Watchlists + alert payload generation
- [x] Static dashboard (zero-build)
- [ ] Checkpoint #2 prototype submission (by 2026-12-22)
- [ ] Direct subtensor RPC adapter; risk-history tracking; validator view
- [ ] Hosted demo + 3–5 minute demo video
- [ ] Final submission (by 2027-01-11; deadline 2027-01-12 23:59 UTC+8)

## Originality & disclosure

All code in this repository is original, written during the hackathon period
for this entry. It builds on public chain data and public documentation of
the deregistration/immunity mechanism; it does not copy any existing
dashboard, explorer, or competing hackathon project. Data-source assumptions
and model simplifications are documented in `docs/CONTRACT.md` and in code
docstrings.

## License

MIT — see [LICENSE](LICENSE).
