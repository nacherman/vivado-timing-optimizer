#!/usr/bin/env python3
#============================================================================
# File:     src/eco_candidates.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   ECO (Engineering Change Order) candidate finder for post-route timing
#   improvement.  Analyzes timing reports to identify two classes of
#   high-value ECO operations:
#
#   1. LUT CONE COMBINING (remove 1 logic level)
#      Finds pairs of consecutive LUT6/LUT5 on the critical path where
#      the intermediate output has fanout=1.  These can be merged into a
#      single LUT6, removing one logic level and ~0.1-0.2 ns of delay.
#      Requires: the merged function must fit in 6 inputs.
#      Tool: RapidWright LUTTools.java or Vivado TCL (for LUT6_2).
#
#   2. FANOUT SPLITTING (reduce high-fanout routing delay)
#      Finds nets with fanout > threshold where the driver is far from
#      most sinks.  These can be replicated: clone the driver cell and
#      place the copy near a remote sink cluster.
#      Each split eliminates a long cross-region route (~0.4-1.0 ns).
#
#   3. LOGIC LEVEL ANALYSIS
#      Counts logic levels per path, identifies paths with > 8 levels
#      (which almost always require RTL pipelining to fix at 200 MHz).
#
# Usage:
#   python3 src/eco_candidates.py /tmp/vtopt_phase16_timing.rpt
#   python3 src/eco_candidates.py /tmp/vtopt_*.rpt --min-slack -3.0
#
# Output: /tmp/vtopt_eco_candidates.csv
#
# License:  MIT
#============================================================================

import argparse
import csv
import re
import sys
from pathlib import Path
from collections import defaultdict


# XC7Z010 constants (SLICE_X0..X43, midpoint at X22; HROW at Y50)
HROW_Y = 50
X_MID = 22


def clock_region(x, y):
    rx = 0 if x < X_MID else 1
    ry = 0 if y < HROW_Y else 1
    return f"X{rx}Y{ry}"


def parse_location(s):
    m = re.match(r'(\w+)_X(\d+)Y(\d+)', s)
    if m:
        return m.group(1), int(m.group(2)), int(m.group(3))
    return None, None, None


def parse_paths(filepath):
    """Parse timing report: extract path segments with cell types, fanout, delays."""
    paths = []
    current = None
    in_data = False

    with open(filepath) as f:
        lines = f.readlines()

    i = 0
    while i < len(lines):
        line = lines[i].rstrip()

        # New path
        m = re.match(r'\s*Slack \((VIOLATED|MET)\)\s*:\s+([-\d.]+)ns', line)
        if m:
            if current and current['cells']:
                paths.append(current)
            current = {
                'slack': float(m.group(2)),
                'violated': m.group(1) == 'VIOLATED',
                'cells': [],
                'nets': [],
            }
            in_data = False
            i += 1
            continue

        if current is None:
            i += 1
            continue

        # Data path header
        if re.match(r'\s*Location\s+Delay type', line):
            in_data = True
            i += 2
            continue

        if not in_data or not line.strip():
            i += 1
            continue

        # Cell line
        cm = re.match(r'\s+(\S+_X\d+Y\d+)\s+(\S+)\s+\(?(Prop_\S+)?\)?\s*([-\d.]+)?\s+([-\d.]+)?\s+[rf]?\s+(.*)', line)
        if cm:
            loc, prim, prop = cm.group(1), cm.group(2), cm.group(3) or ''
            incr = float(cm.group(4)) if cm.group(4) else 0.0
            cumul = float(cm.group(5)) if cm.group(5) else 0.0
            pin_path = cm.group(6).strip()
            site_type, x, y = parse_location(loc)
            if site_type:
                is_lut = 'lut' in prop.lower() or 'lut' in prim.lower()
                is_carry = 'carry' in prop.lower()
                is_bram = 'ram' in prim.lower() or 'bram' in prop.lower()
                current['cells'].append({
                    'loc': loc, 'site': site_type, 'x': x, 'y': y,
                    'prim': prim, 'prop': prop,
                    'logic_delay': incr, 'cumul': cumul,
                    'pin': pin_path,
                    'is_lut': is_lut, 'is_carry': is_carry, 'is_bram': is_bram,
                })
            i += 1
            continue

        # Net line
        nm = re.match(r'\s+net\s+\(fo=(\d+),\s*(\w+)\)\s+([-\d.]+)\s+([-\d.]+)\s+(.*)', line)
        if nm:
            current['nets'].append({
                'fanout': int(nm.group(1)),
                'routed': nm.group(2),
                'net_delay': float(nm.group(3)),
                'cumul': float(nm.group(4)),
                'net_name': nm.group(5).strip(),
                'src_idx': len(current['cells']) - 1,
            })
            i += 1
            continue

        i += 1

    if current and current['cells']:
        paths.append(current)
    return paths


def find_lut_combine_candidates(paths, min_slack=-5.0):
    """
    Find consecutive LUT pairs on critical paths where:
    - Both are LUT primitives
    - The intermediate net has fanout=1 (not shared elsewhere)
    - Both fit on the same critical path

    These are candidates for LUT cone combining (merge to LUT6, -1 logic level).
    """
    candidates = []

    for path in paths:
        if path['slack'] > min_slack:
            continue

        cells = path['cells']
        nets = path['nets']

        # Build: cell[i] -> net -> cell[i+1]
        net_by_src = {n['src_idx']: n for n in nets}

        for i in range(len(cells) - 1):
            c0 = cells[i]
            c1 = cells[i + 1]

            if not (c0['is_lut'] and c1['is_lut']):
                continue

            net = net_by_src.get(i)
            if net is None:
                continue

            if net['fanout'] != 1:
                continue  # Intermediate net is shared, can't merge

            # Estimate savings: removing one LUT propagation delay
            savings_ns = c1['logic_delay']  # propagation delay of c1
            route_savings = net['net_delay']  # routing between the two

            candidates.append({
                'type': 'LUT_COMBINE',
                'path_slack_ns': path['slack'],
                'src_cell': c0['pin'],
                'src_loc': c0['loc'],
                'sink_cell': c1['pin'],
                'sink_loc': c1['loc'],
                'inter_net': net['net_name'],
                'inter_fanout': 1,
                'est_logic_savings_ns': round(savings_ns, 4),
                'est_route_savings_ns': round(route_savings, 4),
                'est_total_savings_ns': round(savings_ns + route_savings, 4),
                'action': f'Merge LUT pair into single LUT6 — saves ~{savings_ns+route_savings:.3f} ns',
            })

    return candidates


def find_fanout_split_candidates(paths, fanout_threshold=32):
    """
    Find high-fanout nets on critical paths where splitting the driver
    would reduce long routing delays.

    A fanout split: clone the driver cell, place copy near remote sinks.
    Each split saves roughly the cross-region route delay (~0.4-1.0 ns).
    """
    candidates = []
    seen_nets = set()

    for path in paths:
        cells = path['cells']
        nets = path['nets']
        net_by_src = {n['src_idx']: n for n in nets}

        for i, cell in enumerate(cells):
            net = net_by_src.get(i)
            if net is None:
                continue
            if net['fanout'] < fanout_threshold:
                continue
            if net['net_name'] in seen_nets:
                continue

            # Check if sink is far from source
            if i + 1 >= len(cells):
                continue
            sink = cells[i + 1]
            dx = abs(sink['x'] - cell['x'])
            dy = abs(sink['y'] - cell['y'])

            src_region = clock_region(cell['x'], cell['y'])
            sink_region = clock_region(sink['x'], sink['y'])
            crosses = src_region != sink_region

            # Only flag if there's significant routing overhead
            if net['net_delay'] < 0.5 and not crosses:
                continue

            seen_nets.add(net['net_name'])
            candidates.append({
                'type': 'FANOUT_SPLIT',
                'path_slack_ns': path['slack'],
                'driver_cell': cell['pin'],
                'driver_loc': cell['loc'],
                'net_name': net['net_name'],
                'fanout': net['fanout'],
                'net_delay_ns': net['net_delay'],
                'dx': dx, 'dy': dy,
                'crosses_region': int(crosses),
                'src_region': src_region,
                'sink_region': sink_region,
                'est_savings_ns': round(net['net_delay'] * 0.5, 4),  # 50% savings from split
                'action': (
                    f'Replicate driver near remote sink cluster '
                    f'(fo={net["fanout"]}, delay={net["net_delay"]:.3f}ns'
                    + (', CROSS-REGION' if crosses else '')
                    + f') — est saves {net["net_delay"]*0.5:.3f} ns'
                ),
            })

    return candidates


def logic_level_analysis(paths, target_period_ns=5.0):
    """
    Count logic levels on each path. Paths with > 8 levels at 200 MHz
    are almost certainly RTL-limited.
    """
    results = []
    for path in paths:
        if not path['violated']:
            continue
        cells = path['cells']
        logic_levels = sum(1 for c in cells if c['is_lut'] or c['is_carry'])
        bram_levels = sum(1 for c in cells if c['is_bram'])

        # Categorize
        total_logic = sum(c['logic_delay'] for c in cells)
        total_net = sum(n['net_delay'] for n in path['nets'])
        total = total_logic + total_net
        logic_frac = total_logic / total if total > 0 else 0

        if logic_frac > 0.60:
            category = 'LOGIC_DOMINATED'
            fix = 'RTL: add pipeline register (Rule T1-T5)'
        elif bram_levels > 0:
            category = 'BRAM_PATH'
            fix = 'RTL: register BRAM output or use BRAM cascade'
        elif logic_levels > 8:
            category = 'DEEP_LOGIC'
            fix = 'RTL: reduce logic depth or add pipeline stage'
        else:
            category = 'ROUTING_DOMINATED'
            fix = 'Placement: tighten pblock, re-run with AltSpreadLogic'

        results.append({
            'slack_ns': path['slack'],
            'logic_levels': logic_levels,
            'bram_levels': bram_levels,
            'logic_delay_ns': round(total_logic, 4),
            'route_delay_ns': round(total_net, 4),
            'logic_frac': round(logic_frac, 3),
            'category': category,
            'fix': fix,
        })

    return results


def main():
    p = argparse.ArgumentParser(description='Find ECO candidates from timing reports')
    p.add_argument('reports', nargs='+', help='Vivado timing report files')
    p.add_argument('--min-slack', type=float, default=-5.0,
                   help='Only analyze paths with slack > this (default -5.0)')
    p.add_argument('--fanout-threshold', type=int, default=32,
                   help='Min fanout for fanout-split candidates (default 32)')
    p.add_argument('--output', default='/tmp/vtopt_eco_candidates.csv')
    args = p.parse_args()

    all_paths = []
    for rpt in args.reports:
        if not Path(rpt).exists():
            print(f"  WARNING: {rpt} not found")
            continue
        print(f"  Parsing: {rpt}")
        paths = parse_paths(rpt)
        print(f"    Found {len(paths)} paths")
        all_paths.extend(paths)

    if not all_paths:
        print("No paths found. Check report file format.")
        sys.exit(1)

    print(f"\n=== ECO Analysis: {len(all_paths)} paths ===")

    # Logic level analysis
    levels = logic_level_analysis(all_paths)
    cat_counts = defaultdict(int)
    for l in levels:
        cat_counts[l['category']] += 1

    print(f"\n--- Path Categories ---")
    for cat, n in sorted(cat_counts.items(), key=lambda x: -x[1]):
        print(f"  {cat:25s}: {n} paths")

    rtl_pct = 100 * (cat_counts['LOGIC_DOMINATED'] + cat_counts['BRAM_PATH'] + cat_counts['DEEP_LOGIC']) / max(len(levels), 1)
    print(f"  RTL-limited (needs pipelining): {rtl_pct:.0f}% of failing paths")
    print(f"  Placement-fixable:              {100-rtl_pct:.0f}% of failing paths")

    # LUT combine candidates
    lut_cands = find_lut_combine_candidates(all_paths, args.min_slack)
    print(f"\n--- LUT Cone Combine Candidates: {len(lut_cands)} ---")
    total_lut_savings = sum(c['est_total_savings_ns'] for c in lut_cands)
    print(f"  Total potential delay savings: {total_lut_savings:.3f} ns")
    for c in lut_cands[:5]:
        print(f"  {c['src_loc']} -> {c['sink_loc']}: saves {c['est_total_savings_ns']:.3f} ns")

    # Fanout split candidates
    fo_cands = find_fanout_split_candidates(all_paths, args.fanout_threshold)
    print(f"\n--- Fanout Split Candidates: {len(fo_cands)} ---")
    total_fo_savings = sum(c['est_savings_ns'] for c in fo_cands)
    print(f"  Total potential delay savings: {total_fo_savings:.3f} ns")
    for c in fo_cands[:5]:
        print(f"  {c['driver_loc']} fo={c['fanout']}: saves ~{c['est_savings_ns']:.3f} ns  [{c['action'][:60]}]")

    # Write combined CSV
    all_candidates = []
    fields = set()
    for c in lut_cands + fo_cands:
        fields.update(c.keys())
    fields = sorted(fields)

    with open(args.output, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        for c in lut_cands + fo_cands:
            w.writerow({k: c.get(k, '') for k in fields})

    print(f"\n  ECO candidates written to: {args.output}")

    print(f"\n=== Prioritized Recommendations ===")
    print(f"  1. RTL pipelining needed for {cat_counts['LOGIC_DOMINATED'] + cat_counts['BRAM_PATH']} paths")
    print(f"     → Apply Rule T2: register BRAM/CARRY4 outputs")
    if lut_cands:
        best = max(lut_cands, key=lambda c: c['est_total_savings_ns'])
        print(f"  2. Best LUT combine: {best['src_loc']}->{best['sink_loc']} saves {best['est_total_savings_ns']:.3f} ns")
    if fo_cands:
        best = max(fo_cands, key=lambda c: c['est_savings_ns'])
        print(f"  3. Best fanout split: {best['driver_loc']} fo={best['fanout']} saves ~{best['est_savings_ns']:.3f} ns")
    print()


if __name__ == '__main__':
    main()
