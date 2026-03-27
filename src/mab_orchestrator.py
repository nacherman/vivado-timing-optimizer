#!/usr/bin/env python3
#============================================================================
# File:     src/mab_orchestrator.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-27
#
# Description:
#   Multi-Armed Bandit (MAB) orchestrator for Vivado directive exploration.
#   Replaces the static 4-seed parallel sweep with UCB1-driven dynamic
#   resource allocation.
#
#   Based on DATuner (FPGA23) + InTime approach, adapted for XC7Z010.
#
#   Why MAB beats static sweep:
#   - Static 4-seed sweep wastes time on seeds that find WNS=-3.0 ns while
#     a better seed found WNS=+0.1 ns in iteration 2.
#   - UCB1 allocates more budget to the promising seed neighborhood.
#   - DATuner paper: up to 11x speedup vs static for same WNS target.
#
#   UCB1 formula (Auer et al. 2002):
#     payoff(i, t) = x̄_i + sqrt(2 * ln(t) / n_i)
#   Where:
#     x̄_i = average WNS achieved by strategy i
#     n_i  = number of times strategy i was chosen
#     t    = total strategies tried so far
#   Strategy with highest payoff gets the next implementation run.
#
#   Strategy space (directive combinations for XC7Z010):
#     place_design: Explore, ExtraTimingOpt, AggressiveExplore, AltSpreadLogic_low
#     phys_opt:     AggressiveExplore, Explore
#     route:        AggressiveExplore, Explore
#     → 4×2×2 = 16 strategies (pruned to 8 most distinct ones)
#
#   Workflow:
#   1. Start with 4 parallel initial runs (cold start — need initial estimates)
#   2. Parse WNS from results; update UCB1 bandit state
#   3. Next 4 runs: pick 4 highest UCB1 payoff strategies
#   4. Repeat until budget exhausted or WNS >= 0
#   5. Output: best DCP path, best WNS, strategy history
#
# Usage:
#   python3 src/mab_orchestrator.py --xpr myproject.xpr --budget 16
#   python3 src/mab_orchestrator.py --results-csv /tmp/mdi_results.csv --round 2
#
# Integration with Vivado:
#   This script reads WNS results from multi_directive_impl.tcl output CSV
#   and writes the next run's directive list for Vivado to consume.
#============================================================================

import argparse
import json
import math
import random
import sys
from pathlib import Path

import numpy as np


# ---- Strategy space --------------------------------------------------------
# 8 most distinct directive combinations for XC7Z010 at 85%+ utilization.
# Selection rationale (from NLM paper synthesis + empirical evidence):
#   - ExtraTimingOpt gives best WNS on timing-critical paths (BRAM fanout)
#   - AggressiveExplore + AggressiveExplore route is best for congestion
#   - AltSpreadLogic_low spreads logic to reduce BRAM congestion (not AltSpreadLogic_high
#     which pushes FSMs away from BRAMs)

STRATEGIES = [
    {'id': 0, 'place': 'Explore',           'phys_opt': 'AggressiveExplore', 'route': 'AggressiveExplore'},
    {'id': 1, 'place': 'ExtraTimingOpt',    'phys_opt': 'AggressiveExplore', 'route': 'AggressiveExplore'},
    {'id': 2, 'place': 'AggressiveExplore', 'phys_opt': 'AggressiveExplore', 'route': 'AggressiveExplore'},
    {'id': 3, 'place': 'AltSpreadLogic_low','phys_opt': 'Explore',           'route': 'Explore'},
    {'id': 4, 'place': 'Explore',           'phys_opt': 'Explore',           'route': 'AggressiveExplore'},
    {'id': 5, 'place': 'ExtraTimingOpt',    'phys_opt': 'Explore',           'route': 'Explore'},
    {'id': 6, 'place': 'AggressiveExplore', 'phys_opt': 'Explore',           'route': 'Explore'},
    {'id': 7, 'place': 'AltSpreadLogic_low','phys_opt': 'AggressiveExplore', 'route': 'AggressiveExplore'},
]

N_STRATEGIES = len(STRATEGIES)
PARALLEL_SLOTS = 4  # run this many strategies in parallel per round


# ---- UCB1 Bandit -----------------------------------------------------------

class UCB1Bandit:
    """UCB1 multi-armed bandit for Vivado directive selection.

    payoff(i, t) = x̄_i + sqrt(2 * ln(t) / n_i)
    """

    def __init__(self, n_arms, wns_floor=-5.0, wns_ceil=0.5):
        self.n_arms    = n_arms
        self.wns_floor = wns_floor   # worst WNS expected (normalization lower bound)
        self.wns_ceil  = wns_ceil    # best WNS expected  (normalization upper bound)
        self.counts    = np.zeros(n_arms)   # n_i: times each arm was chosen
        self.rewards   = np.zeros(n_arms)   # cumulative normalized WNS
        self.history   = []                 # [{round, arm, wns_ns, ucb_score}, ...]
        self.t         = 0                  # total pulls

    def _normalize(self, wns_ns):
        """Map WNS to [0, 1] reward (higher is better)."""
        r = (wns_ns - self.wns_floor) / (self.wns_ceil - self.wns_floor)
        return max(0.0, min(1.0, r))

    def ucb_score(self, arm):
        """Compute UCB1 score for a given arm."""
        if self.counts[arm] == 0:
            return float('inf')  # unexplored arms get infinite score
        x_bar = self.rewards[arm] / self.counts[arm]
        exploration = math.sqrt(2.0 * math.log(self.t) / self.counts[arm])
        return x_bar + exploration

    def select_arms(self, n=PARALLEL_SLOTS):
        """Select n arms with highest UCB1 scores.

        Returns list of arm indices (strategy IDs).
        """
        scores = [self.ucb_score(i) for i in range(self.n_arms)]
        # Rank by score descending; pick top n (unique arms only)
        ranked = sorted(range(self.n_arms), key=lambda i: -scores[i])
        return ranked[:n]

    def update(self, arm, wns_ns):
        """Record a result and update bandit state."""
        reward = self._normalize(wns_ns)
        self.counts[arm]  += 1
        self.rewards[arm] += reward
        self.t            += 1
        self.history.append({
            't':        self.t,
            'arm':      arm,
            'wns_ns':   wns_ns,
            'reward':   reward,
            'ucb_score': self.ucb_score(arm),
            'strategy': STRATEGIES[arm],
        })

    def best_arm(self):
        """Return the arm with highest average reward (not UCB score)."""
        if self.t == 0:
            return 0
        avgs = np.where(self.counts > 0,
                        self.rewards / np.maximum(self.counts, 1), -np.inf)
        return int(np.argmax(avgs))

    def best_wns(self):
        """Return the best WNS seen across all arms."""
        if not self.history:
            return -999.0
        return max(h['wns_ns'] for h in self.history)

    def summary(self):
        """Return a dict summarising bandit state."""
        rows = []
        for i in range(self.n_arms):
            s = STRATEGIES[i]
            rows.append({
                'arm':       i,
                'place':     s['place'],
                'phys_opt':  s['phys_opt'],
                'route':     s['route'],
                'pulls':     int(self.counts[i]),
                'avg_reward': float(self.rewards[i] / max(1, self.counts[i])),
                'avg_wns_ns': float(
                    self.wns_floor + (self.rewards[i] / max(1, self.counts[i]))
                    * (self.wns_ceil - self.wns_floor)
                ),
                'ucb_score': self.ucb_score(i),
            })
        rows.sort(key=lambda r: -r['ucb_score'])
        return {
            'total_runs': self.t,
            'best_arm':   self.best_arm(),
            'best_wns_ns': self.best_wns(),
            'strategies':  rows,
        }


# ---- Tcl generator ---------------------------------------------------------

def generate_directive_tcl(selected_arms, run_tag, out_dir='/tmp',
                            out_tcl='/tmp/vtopt_mab_next_runs.tcl'):
    """Generate Tcl to configure and launch the next MAB-selected impl runs.

    Produces a Tcl script compatible with multi_directive_impl.tcl's format
    so the existing pipeline can consume it unchanged.
    """
    lines = [
        '#============================================================================',
        '# File:     (auto-generated by mab_orchestrator.py)',
        '# Author:   Nils_Achermann',
        f'# Date:     2026-03-27',
        '#',
        '# MAB-selected directives for next implementation round.',
        '# Generated by UCB1 bandit based on prior run results.',
        '#============================================================================',
        '',
        f'set mab_run_tag {run_tag}',
        f'set mab_out_dir {out_dir}',
        '',
        '# Selected strategies (UCB1 ranked):',
        f'set place_directives   {{{" ".join(STRATEGIES[a]["place"]    for a in selected_arms)}}}',
        f'set physopt_directives {{{" ".join(STRATEGIES[a]["phys_opt"] for a in selected_arms)}}}',
        f'set route_directives   {{{" ".join(STRATEGIES[a]["route"]    for a in selected_arms)}}}',
        f'set strategy_ids       {{{" ".join(str(a) for a in selected_arms)}}}',
        '',
        '# Source the implementation runner with these directives:',
        '# source tcl/multi_directive_impl.tcl',
    ]
    Path(out_tcl).parent.mkdir(parents=True, exist_ok=True)
    Path(out_tcl).write_text('\n'.join(lines) + '\n')
    return out_tcl


# ---- State persistence -----------------------------------------------------

def save_state(bandit, state_path):
    state = {
        'n_arms':   bandit.n_arms,
        'counts':   bandit.counts.tolist(),
        'rewards':  bandit.rewards.tolist(),
        't':        bandit.t,
        'history':  bandit.history,
        'wns_floor': bandit.wns_floor,
        'wns_ceil':  bandit.wns_ceil,
    }
    Path(state_path).parent.mkdir(parents=True, exist_ok=True)
    with open(state_path, 'w') as f:
        json.dump(state, f, indent=2)


def load_state(state_path):
    with open(state_path) as f:
        s = json.load(f)
    bandit = UCB1Bandit(s['n_arms'], s['wns_floor'], s['wns_ceil'])
    bandit.counts  = np.array(s['counts'])
    bandit.rewards = np.array(s['rewards'])
    bandit.t       = s['t']
    bandit.history = s['history']
    return bandit


# ---- CSV result parser -----------------------------------------------------

def parse_results_csv(csv_path):
    """Parse WNS results from multi_directive_impl.tcl output CSV.

    Expected columns: run, opt_directive, place_directive, physopt_directive,
                      route_directive, wns_ns, winner
    Returns list of (arm_id, wns_ns) tuples.
    """
    import csv
    results = []
    try:
        with open(csv_path) as f:
            reader = csv.DictReader(f)
            for row in reader:
                place    = row.get('place_directive', '')
                phys_opt = row.get('physopt_directive', '')
                route    = row.get('route_directive', 'AggressiveExplore')
                wns      = float(row.get('wns_ns', -999.0))

                # Match to strategy arm
                arm_id = None
                for s in STRATEGIES:
                    if (s['place']    == place and
                        s['phys_opt'] == phys_opt and
                        s['route']    == route):
                        arm_id = s['id']
                        break

                if arm_id is None:
                    # Best match on place + phys_opt
                    for s in STRATEGIES:
                        if s['place'] == place and s['phys_opt'] == phys_opt:
                            arm_id = s['id']
                            break

                if arm_id is None:
                    arm_id = 0  # fallback: Explore

                results.append((arm_id, wns))
    except (FileNotFoundError, KeyError, ValueError) as e:
        print(f"  Warning: cannot parse results CSV: {e}")
    return results


# ---- Main ------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(
        description='MAB UCB1 orchestrator for Vivado directive selection (DATuner approach)')
    p.add_argument('--results-csv', metavar='CSV',
        help='WNS results CSV from previous runs (multi_directive_impl.tcl output)')
    p.add_argument('--state', metavar='JSON',
        default='/tmp/vtopt_mab_state.json',
        help='MAB state file for persistence across rounds')
    p.add_argument('--round', type=int, default=1,
        help='Current round number (for log labelling)')
    p.add_argument('--budget', type=int, default=16,
        help='Total implementation budget (runs). Stop if exceeded.')
    p.add_argument('--parallel', type=int, default=PARALLEL_SLOTS,
        help=f'Parallel slots per round (default: {PARALLEL_SLOTS})')
    p.add_argument('--out-tcl', metavar='TCL',
        default='/tmp/vtopt_mab_next_runs.tcl',
        help='Output Tcl for next round directives')
    p.add_argument('--out-dir', default='/tmp',
        help='Output directory for impl runs')
    p.add_argument('--summary', action='store_true',
        help='Print summary of current bandit state and exit')
    args = p.parse_args()

    # ---- load or create bandit state ----
    if Path(args.state).exists():
        print(f"  Loading bandit state: {args.state}")
        bandit = load_state(args.state)
    else:
        print(f"  Creating new bandit state (n_arms={N_STRATEGIES})")
        bandit = UCB1Bandit(N_STRATEGIES)

    # ---- ingest new results ----
    if args.results_csv and Path(args.results_csv).exists():
        results = parse_results_csv(args.results_csv)
        print(f"  Ingested {len(results)} results from {args.results_csv}")
        for arm_id, wns in results:
            bandit.update(arm_id, wns)
            s = STRATEGIES[arm_id]
            flag = " ← CLOSED" if wns >= 0 else ""
            print(f"    Arm {arm_id} ({s['place']:20s}): WNS={wns:+.3f} ns{flag}")
        save_state(bandit, args.state)

    if args.summary:
        summ = bandit.summary()
        print(f"\n  MAB Summary (t={summ['total_runs']}, best WNS={summ['best_wns_ns']:+.3f} ns):")
        for row in summ['strategies']:
            print(f"    [{row['arm']}] {row['place']:20s}  "
                  f"pulls={row['pulls']:2d}  "
                  f"avg_wns={row['avg_wns_ns']:+.3f} ns  "
                  f"ucb={row['ucb_score']:.3f}")
        return

    # ---- check budget ----
    if bandit.t >= args.budget:
        print(f"  Budget exhausted ({bandit.t}/{args.budget} runs)")
        print(f"  Best WNS: {bandit.best_wns():+.3f} ns (arm {bandit.best_arm()})")
        return

    # ---- stop if timing is already closed ----
    if bandit.best_wns() >= 0:
        print(f"  Timing closed (best WNS={bandit.best_wns():+.3f} ns) — no more runs needed.")
        return

    # ---- select next arms ----
    n_next = min(args.parallel, args.budget - bandit.t)
    selected = bandit.select_arms(n_next)
    print(f"\n  Round {args.round}: selecting {n_next} arms (budget {bandit.t}/{args.budget})")
    for a in selected:
        ucb = bandit.ucb_score(a)
        s = STRATEGIES[a]
        print(f"    Arm {a}: {s['place']:20s} | phys={s['phys_opt']:20s} | "
              f"route={s['route']:20s}  UCB={ucb:.3f}")

    # ---- generate Tcl ----
    out_tcl = generate_directive_tcl(
        selected, run_tag=f"mab_r{args.round:02d}",
        out_dir=args.out_dir, out_tcl=args.out_tcl)
    print(f"\n  Tcl written: {out_tcl}")
    print(f"  Source in Vivado: source {out_tcl}")


if __name__ == '__main__':
    main()
