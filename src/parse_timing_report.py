#!/usr/bin/env python3
#============================================================================
# File:     src/parse_timing_report.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Parses Vivado timing report files to extract real path segment features
#   for training the Manhattan distance timing model.  Extracts cell
#   placements (SLICE_X/Y, RAMB36_X/Y, DSP48_X/Y), inter-cell routing
#   delays, logic delays, fanout, and clock-region crossing information.
#
#   This bridges the gap between pure synthetic data and full Vivado
#   export (timing_model_export.tcl): we parse existing report files
#   without needing a running Vivado session.
#
# Usage:
#   python3 src/parse_timing_report.py /tmp/vtopt_phase16_timing.rpt
#   python3 src/parse_timing_report.py /tmp/vtopt_phase16_impl_vtopt_*.rpt
#
# License:  MIT
#============================================================================

import argparse
import csv
import re
import sys
from pathlib import Path


# XC7Z010 constants (SLICE_X0..X43, midpoint at X22; HROW at Y50)
HROW_Y = 50
X_MID = 22


def clock_region(x, y):
    rx = 0 if x < X_MID else 1
    ry = 0 if y < HROW_Y else 1
    return f"X{rx}Y{ry}"


def parse_location(loc_str):
    """Parse a Vivado location string like SLICE_X19Y35 or RAMB36_X1Y8."""
    m = re.match(r'(\w+)_X(\d+)Y(\d+)', loc_str)
    if m:
        site_type = m.group(1)
        x = int(m.group(2))
        y = int(m.group(3))
        return site_type, x, y
    return None, None, None


def classify_cell_type(prop_str):
    """Classify cell type from Prop_ string."""
    if 'carry4' in prop_str.lower():
        return 'CARRY'
    elif 'lut' in prop_str.lower() or 'srl' in prop_str.lower():
        return 'LUT'
    elif 'ramb' in prop_str.lower():
        return 'BRAM'
    elif 'dsp' in prop_str.lower():
        return 'DSP'
    elif 'fdre' in prop_str.lower() or 'fdce' in prop_str.lower() or 'fdpe' in prop_str.lower():
        return 'FF'
    elif 'bufg' in prop_str.lower():
        return 'BUFG'
    elif 'mux' in prop_str.lower():
        return 'MUX'
    return 'OTHER'


def parse_timing_report(filepath):
    """
    Parse a Vivado timing report and extract path segments.

    Returns list of dicts with keys matching timing_model_export.tcl CSV format.
    """
    segments = []

    with open(filepath, 'r') as f:
        lines = f.readlines()

    i = 0
    current_path_slack = None
    in_data_path = False
    path_cells = []  # list of (location, cell_type, incr_ns, cumul_ns, net_name, is_net_line)

    while i < len(lines):
        line = lines[i].rstrip()

        # Detect path slack
        slack_match = re.match(r'\s*Slack \((?:VIOLATED|MET)\)\s*:\s+([-\d.]+)ns', line)
        if slack_match:
            # Process previous path if any
            if path_cells and current_path_slack is not None:
                segments.extend(extract_segments(path_cells, current_path_slack))

            current_path_slack = float(slack_match.group(1))
            path_cells = []
            in_data_path = False
            i += 1
            continue

        # Detect data path start (after "Location" header line)
        if re.match(r'\s*Location\s+Delay type', line):
            in_data_path = True
            i += 2  # skip header + separator
            continue

        # Detect data path end
        if in_data_path and line.strip().startswith('---') and len(line.strip()) > 30:
            in_data_path = False
            i += 1
            continue

        # Parse data path lines
        if in_data_path and line.strip():
            # Two formats:
            # 1. Cell line: "    SLICE_X19Y35         CARRY4 (Prop_carry4_CI_CO[3])  0.114  8.042 r  cell/pin"
            # 2. Net line:  "                         net (fo=16, routed)            0.758  7.234    net_name"

            # Cell line with location
            cell_match = re.match(
                r'\s+(\S+_X\d+Y\d+)\s+(\S+)\s+\(?(Prop_\S+|Setup_\S+|Hold_\S+)?\)?\s*([-\d.]+)?\s+([-\d.]+)?\s+[rf]?\s*(.*)',
                line
            )
            if cell_match:
                loc = cell_match.group(1)
                cell_prim = cell_match.group(2)
                prop = cell_match.group(3) or ''
                incr = float(cell_match.group(4)) if cell_match.group(4) else 0.0
                cumul = float(cell_match.group(5)) if cell_match.group(5) else 0.0
                pin_path = cell_match.group(6).strip() if cell_match.group(6) else ''

                site_type, x, y = parse_location(loc)
                if site_type:
                    cell_type = classify_cell_type(prop) if prop else classify_cell_type(cell_prim)
                    path_cells.append({
                        'location': loc,
                        'site_type': site_type,
                        'x': x, 'y': y,
                        'cell_type': cell_type,
                        'logic_delay': incr,
                        'cumul': cumul,
                        'pin': pin_path,
                        'is_net': False,
                    })
                i += 1
                continue

            # Cell line without delay (clock pin arrival)
            cell_match2 = re.match(r'\s+(\S+_X\d+Y\d+)\s+(\S+)\s+[rf]?\s*(.*)', line)
            if cell_match2:
                loc = cell_match2.group(1)
                site_type, x, y = parse_location(loc)
                if site_type:
                    path_cells.append({
                        'location': loc,
                        'site_type': site_type,
                        'x': x, 'y': y,
                        'cell_type': classify_cell_type(cell_match2.group(2)),
                        'logic_delay': 0.0,
                        'cumul': 0.0,
                        'pin': cell_match2.group(3).strip(),
                        'is_net': False,
                    })
                i += 1
                continue

            # Net line
            net_match = re.match(r'\s+net\s+\(fo=(\d+),\s*(\w+)\)\s+([-\d.]+)\s+([-\d.]+)\s+(.*)', line)
            if net_match:
                fanout = int(net_match.group(1))
                route_type = net_match.group(2)
                incr = float(net_match.group(3))
                cumul = float(net_match.group(4))
                net_name = net_match.group(5).strip()

                path_cells.append({
                    'is_net': True,
                    'fanout': fanout,
                    'route_type': route_type,
                    'net_delay': incr,
                    'cumul': cumul,
                    'net_name': net_name,
                })
                i += 1
                continue

        i += 1

    # Process last path
    if path_cells and current_path_slack is not None:
        segments.extend(extract_segments(path_cells, current_path_slack))

    return segments


def extract_segments(path_cells, path_slack):
    """Extract cell-to-cell segments from a parsed path."""
    segments = []

    # Build pairs: cell → net → cell
    prev_cell = None
    prev_net = None

    for item in path_cells:
        if not item['is_net'] and item.get('x') is not None:
            if prev_cell is not None and prev_net is not None:
                src = prev_cell
                sink = item
                net = prev_net

                dx = abs(sink['x'] - src['x'])
                dy = abs(sink['y'] - src['y'])

                src_region = clock_region(src['x'], src['y'])
                sink_region = clock_region(sink['x'], sink['y'])
                crosses = 1 if src_region != sink_region else 0

                is_carry = 1 if src['cell_type'] == 'CARRY' or sink['cell_type'] == 'CARRY' else 0

                segments.append({
                    'src_cell': src.get('pin', ''),
                    'src_type': src['cell_type'],
                    'src_x': src['x'],
                    'src_y': src['y'],
                    'src_region': src_region,
                    'sink_cell': sink.get('pin', ''),
                    'sink_type': sink['cell_type'],
                    'sink_x': sink['x'],
                    'sink_y': sink['y'],
                    'sink_region': sink_region,
                    'net_name': net.get('net_name', ''),
                    'fanout': net.get('fanout', 1),
                    'delta_x': dx,
                    'delta_y': dy,
                    'crosses_region': crosses,
                    'is_carry': is_carry,
                    'path_slack_ns': path_slack,
                    'net_delay_ns': net.get('net_delay', 0.0),
                    'logic_delay_ns': sink.get('logic_delay', 0.0),
                    'total_path_delay_ns': net.get('net_delay', 0.0) + sink.get('logic_delay', 0.0),
                })

            prev_cell = item
            prev_net = None
        elif item['is_net']:
            prev_net = item

    return segments


def main():
    p = argparse.ArgumentParser(
        description='Parse Vivado timing reports to extract training features'
    )
    p.add_argument('reports', nargs='+', help='Timing report files (.rpt)')
    p.add_argument('--output', default='/tmp/vtopt_real_timing_features.csv',
                   help='Output CSV')
    p.add_argument('--min-net-delay', type=float, default=0.0,
                   help='Skip segments with net delay below this (default: 0)')
    args = p.parse_args()

    all_segments = []
    for rpt in args.reports:
        if not Path(rpt).exists():
            print(f"  WARNING: {rpt} not found, skipping")
            continue
        print(f"  Parsing: {rpt}")
        segs = parse_timing_report(rpt)
        print(f"    Extracted {len(segs)} path segments")
        all_segments.extend(segs)

    # Filter
    if args.min_net_delay > 0:
        before = len(all_segments)
        all_segments = [s for s in all_segments if s['net_delay_ns'] >= args.min_net_delay]
        print(f"  Filtered: {before} -> {len(all_segments)} (min_net_delay={args.min_net_delay})")

    if not all_segments:
        print("ERROR: No segments extracted from any report.")
        sys.exit(1)

    # Write CSV
    header = [
        'src_cell', 'src_type', 'src_x', 'src_y', 'src_region',
        'sink_cell', 'sink_type', 'sink_x', 'sink_y', 'sink_region',
        'net_name', 'fanout', 'delta_x', 'delta_y', 'crosses_region',
        'is_carry', 'path_slack_ns', 'net_delay_ns', 'logic_delay_ns',
        'total_path_delay_ns',
    ]

    with open(args.output, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        w.writerows(all_segments)

    print(f"\nWritten {len(all_segments)} segments to {args.output}")

    # Stats
    net_delays = [s['net_delay_ns'] for s in all_segments if s['net_delay_ns'] > 0]
    if net_delays:
        print(f"\nReal routing delay stats:")
        print(f"  Count: {len(net_delays)}")
        print(f"  Min:   {min(net_delays):.4f} ns")
        print(f"  Max:   {max(net_delays):.4f} ns")
        print(f"  Mean:  {sum(net_delays)/len(net_delays):.4f} ns")

        # Delta stats
        dxs = [s['delta_x'] for s in all_segments if s['net_delay_ns'] > 0]
        dys = [s['delta_y'] for s in all_segments if s['net_delay_ns'] > 0]
        print(f"\n  dx: min={min(dxs)}, max={max(dxs)}, mean={sum(dxs)/len(dxs):.1f}")
        print(f"  dy: min={min(dys)}, max={max(dys)}, mean={sum(dys)/len(dys):.1f}")

        crossings = sum(1 for s in all_segments if s['crosses_region'] == 1 and s['net_delay_ns'] > 0)
        carries = sum(1 for s in all_segments if s['is_carry'] == 1 and s['net_delay_ns'] > 0)
        print(f"  Crossings: {crossings}/{len(net_delays)} ({100*crossings/len(net_delays):.1f}%)")
        print(f"  CARRY4:    {carries}/{len(net_delays)} ({100*carries/len(net_delays):.1f}%)")

        # Per-type delay averages
        type_delays = {}
        for s in all_segments:
            if s['net_delay_ns'] > 0:
                key = f"{s['src_type']}->{s['sink_type']}"
                type_delays.setdefault(key, []).append(s['net_delay_ns'])

        print(f"\n  Delay by connection type:")
        for key in sorted(type_delays, key=lambda k: -sum(type_delays[k])/len(type_delays[k])):
            vals = type_delays[key]
            print(f"    {key:15s}: mean={sum(vals)/len(vals):.4f} ns, n={len(vals)}")


if __name__ == '__main__':
    main()
