#!/usr/bin/env python3
#============================================================================
# File:     src/cell_replication.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Identifies flip-flop replication candidates from the netlist graph
#   exported by netlist_graph_export.tcl.  High-fanout registers whose
#   sinks span multiple clock regions incur massive routing penalties
#   (0.5-1.5 ns per HROW crossing).  Replicating these FFs — placing one
#   copy per clock region — eliminates cross-region routing for control
#   signals.
#
#   Selection criteria:
#   1. Source cell is a flip-flop (FDRE, FDSE, FDCE, FDPE)
#   2. Fanout exceeds threshold (default: 16)
#   3. Sinks span 2 or more clock regions
#   4. Net appears on timing-critical paths (slack < threshold)
#
#   Output: Tcl script (apply_replication.tcl input) with copy_cell and
#   rewire commands, plus JSON analysis report.
#
# Usage:
#   python3 tools/cell_replication.py --file /tmp/vtopt_netlist_graph.csv
#   python3 tools/cell_replication.py --file graph.csv --fanout-threshold 8
#   python3 tools/cell_replication.py --file graph.csv --out-tcl /tmp/replicate.tcl
#
# Must run BEFORE place_design — post-route replication destroys legality.
#============================================================================

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import pandas as pd


# XC7Z010 clock regions (4 regions, SLICE_X0..X43, midpoint at X22):
#   X0Y0: X=0-21, Y=0-49
#   X1Y0: X=22-43, Y=0-49
#   X0Y1: X=0-21, Y=50-99
#   X1Y1: X=22-43, Y=50-99
def get_clock_region(x, y):
    """Determine clock region from SLICE coordinates."""
    if x < 0 or y < 0:
        return 'unknown'
    rx = 1 if x >= 22 else 0
    ry = 1 if y >= 50 else 0
    return f'X{rx}Y{ry}'


FF_TYPES = {'FF', 'FDRE', 'FDSE', 'FDCE', 'FDPE', 'FDRE_1', 'FDSE_1', 'FDCE_1', 'FDPE_1'}


def find_replication_candidates(df, fanout_threshold=16, slack_threshold=1.0,
                                 min_regions=2):
    """Find FF cells whose high-fanout nets span multiple clock regions.

    Args:
        df: DataFrame from netlist_graph_export.tcl CSV
        fanout_threshold: minimum fanout to consider
        slack_threshold: maximum slack (ns) for timing-critical nets
        min_regions: minimum number of distinct clock regions among sinks

    Returns:
        List of candidate dicts with replication details
    """
    candidates = []

    # Group edges by source cell (each FF driving multiple sinks)
    src_groups = df.groupby('src_cell')

    for src_cell, group in src_groups:
        # Check if source is a flip-flop
        src_type = group['src_type'].iloc[0]
        if src_type not in FF_TYPES:
            continue

        # Check fanout threshold
        total_fanout = len(group)
        if total_fanout < fanout_threshold:
            continue

        # Determine sink clock regions
        sink_regions = defaultdict(list)
        for _, row in group.iterrows():
            sink_x = int(row.get('sink_x', -1))
            sink_y = int(row.get('sink_y', -1))
            region = get_clock_region(sink_x, sink_y)
            if region != 'unknown':
                sink_regions[region].append({
                    'cell': row['sink_cell'],
                    'type': row['sink_type'],
                    'x': sink_x,
                    'y': sink_y,
                    'net': row.get('net_name', ''),
                })

        # Check if sinks span enough regions
        if len(sink_regions) < min_regions:
            continue

        # Check timing criticality (at least one edge with tight slack)
        slack_values = pd.to_numeric(group['slack_ns'], errors='coerce')
        worst_slack = slack_values.min()
        is_critical = worst_slack < slack_threshold

        # Source placement
        src_x = int(group['src_x'].iloc[0])
        src_y = int(group['src_y'].iloc[0])
        src_region = get_clock_region(src_x, src_y)
        src_hier = group.get('src_hier', pd.Series([''])).iloc[0]

        # Determine which regions need replicas
        # The original stays in its current region; replicas go to other regions
        replica_regions = [r for r in sink_regions.keys() if r != src_region]

        candidates.append({
            'cell': src_cell,
            'type': src_type,
            'hier': src_hier,
            'x': src_x,
            'y': src_y,
            'region': src_region,
            'fanout': total_fanout,
            'worst_slack': float(worst_slack) if not pd.isna(worst_slack) else 999.0,
            'is_critical': is_critical,
            'n_regions': len(sink_regions),
            'sink_regions': {r: len(sinks) for r, sinks in sink_regions.items()},
            'replica_regions': replica_regions,
            'n_replicas': len(replica_regions),
            'sinks_per_region': dict(sink_regions),
        })

    # UTPlaceF net-pin scoring (Eq. from STRATEGY_SYNTHESIS.md):
    #   SCORE(c, s) = Σ_{e ∈ Net(c)} [InternalPins(e,c) - 1] / [TotalPins(e) - 1]
    # This rewards candidates whose replication absorbs the most external routing.
    # For each candidate, compute how many sink pins are in regions OTHER than the
    # source region — these become "internalized" by placing a replica there.
    for c in candidates:
        total_pins = c['fanout'] + 1  # +1 for source pin
        # Pins that stay in source region (already internal)
        same_region_sinks = c['sink_regions'].get(c['region'], 0)
        internal_pins = same_region_sinks + 1  # sinks in src region + src itself
        # Net-pin score: fraction of pins that are external (benefit of replication)
        if total_pins > 1:
            c['netpin_score'] = (total_pins - internal_pins) / (total_pins - 1)
        else:
            c['netpin_score'] = 0.0

    # Sort by: timing criticality first, then net-pin score (higher is better),
    # then number of regions (more spread = more benefit)
    candidates.sort(key=lambda c: (c['worst_slack'], -c['netpin_score'], -c['n_regions']))

    return candidates


def generate_replication_tcl(candidates, output_path, max_replicas=50):
    """Generate Tcl script to clone cells and rewire sinks.

    The generated script uses Vivado's `create_cell` and net manipulation
    commands to create physical replicas of high-fanout FFs, one per
    additional clock region.  Sinks in each region are disconnected from
    the original and reconnected to the local replica.

    Args:
        candidates: list of candidate dicts from find_replication_candidates
        output_path: path to write the Tcl script
        max_replicas: maximum total replicas to create
    """
    lines = []
    lines.append('#============================================================================')
    lines.append('# File:     (auto-generated by cell_replication.py)')
    lines.append('# Author:   Nils_Achermann')
    lines.append(f'# Date:     2026-03-26')
    lines.append('#')
    lines.append('# Description:')
    lines.append('#   Auto-generated cell replication commands.')
    lines.append('#   Creates replicas of high-fanout FFs in each clock region')
    lines.append('#   to eliminate cross-region routing penalties.')
    lines.append('#')
    lines.append('# Usage (run after synth_design, BEFORE place_design):')
    lines.append('#   source <this_file>')
    lines.append('#============================================================================')
    lines.append('')

    replica_count = 0
    replicated_cells = 0

    for cand in candidates:
        if replica_count >= max_replicas:
            break

        cell = cand['cell']
        cell_type = cand['type']
        replica_regions = cand['replica_regions']
        sinks_per_region = cand['sinks_per_region']

        if not replica_regions:
            continue

        lines.append(f'# ---- Replicate: {cell} ----')
        lines.append(f'# Fanout: {cand["fanout"]}, Regions: {cand["n_regions"]}, '
                     f'Worst slack: {cand["worst_slack"]:.3f} ns')

        for region in replica_regions:
            if replica_count >= max_replicas:
                break

            replica_name = f'{cell}_replica_{region}'
            sinks = sinks_per_region.get(region, [])

            if not sinks:
                continue

            lines.append(f'')
            lines.append(f'# Replica for region {region} ({len(sinks)} sinks)')
            lines.append(f'catch {{')

            # Create the replica cell (same primitive type as original)
            # Use create_cell for post-synthesis netlist manipulation
            lines.append(f'    # Create replica')
            lines.append(f'    create_cell -reference {cell_type} {replica_name}')
            lines.append(f'')

            # Connect replica clock, reset, CE from same source as original
            lines.append(f'    # Connect replica clock/reset/CE from original')
            lines.append(f'    set orig_clk_net [get_nets -of_objects [get_pins {cell}/C] -quiet]')
            lines.append(f'    if {{[llength $orig_clk_net] > 0}} {{')
            lines.append(f'        connect_net -net $orig_clk_net [get_pins {replica_name}/C]')
            lines.append(f'    }}')
            lines.append(f'')

            # Connect D input from same source
            lines.append(f'    set orig_d_net [get_nets -of_objects [get_pins {cell}/D] -quiet]')
            lines.append(f'    if {{[llength $orig_d_net] > 0}} {{')
            lines.append(f'        connect_net -net $orig_d_net [get_pins {replica_name}/D]')
            lines.append(f'    }}')
            lines.append(f'')

            # Connect reset (R or CLR depending on FF type)
            if cell_type in ('FDCE', 'FDCE_1'):
                rst_pin = 'CLR'
            elif cell_type in ('FDPE', 'FDPE_1'):
                rst_pin = 'PRE'
            else:
                rst_pin = 'R'

            lines.append(f'    set orig_rst_net [get_nets -of_objects [get_pins {cell}/{rst_pin}] -quiet]')
            lines.append(f'    if {{[llength $orig_rst_net] > 0}} {{')
            lines.append(f'        connect_net -net $orig_rst_net [get_pins {replica_name}/{rst_pin}]')
            lines.append(f'    }}')
            lines.append(f'')

            # Connect CE from same source
            lines.append(f'    set orig_ce_net [get_nets -of_objects [get_pins {cell}/CE] -quiet]')
            lines.append(f'    if {{[llength $orig_ce_net] > 0}} {{')
            lines.append(f'        connect_net -net $orig_ce_net [get_pins {replica_name}/CE]')
            lines.append(f'    }}')
            lines.append(f'')

            # Create a new net for the replica output
            replica_net = f'{cell}_replica_{region}_Q'
            lines.append(f'    # Create output net for replica')
            lines.append(f'    create_net {replica_net}')
            lines.append(f'    connect_net -net [get_nets {replica_net}] [get_pins {replica_name}/Q]')
            lines.append(f'')

            # Rewire sinks: disconnect from original Q net, connect to replica Q net
            lines.append(f'    # Rewire sinks in region {region} to replica')
            lines.append(f'    set orig_q_net [get_nets -of_objects [get_pins {cell}/Q] -quiet]')

            for sink in sinks:
                sink_cell = sink['cell']
                # We need to find which pin of the sink is connected to this net
                # For simplicity, disconnect all input pins of the sink that connect to orig Q
                lines.append(f'    foreach pin [get_pins -of_objects [get_cells {sink_cell}] '
                            f'-filter {{DIRECTION == IN}} -quiet] {{')
                lines.append(f'        set pin_net [get_nets -of_objects $pin -quiet]')
                lines.append(f'        if {{[llength $pin_net] > 0 && '
                            f'[get_property NAME $pin_net] eq [get_property NAME $orig_q_net]}} {{')
                lines.append(f'            disconnect_net -net $orig_q_net $pin')
                lines.append(f'            connect_net -net [get_nets {replica_net}] $pin')
                lines.append(f'        }}')
                lines.append(f'    }}')

            lines.append(f'}} err')
            lines.append(f'if {{$err ne ""}} {{')
            lines.append(f'    puts "WARNING: Failed to replicate {cell} for region {region}: $err"')
            lines.append(f'}}')
            lines.append(f'')

            replica_count += 1

        replicated_cells += 1

    # Summary
    lines.append(f'')
    lines.append(f'puts "INFO \\[cell_replication\\] Replication complete."')
    lines.append(f'puts "  Cells replicated: {replicated_cells}"')
    lines.append(f'puts "  Total replicas created: {replica_count}"')

    with open(output_path, 'w') as f:
        f.write('\n'.join(lines) + '\n')


def main():
    p = argparse.ArgumentParser(
        description='Identify FF replication candidates from netlist graph'
    )
    p.add_argument('--file', default='/tmp/vtopt_netlist_graph.csv',
                   help='Netlist graph CSV (from netlist_graph_export.tcl)')
    p.add_argument('--fanout-threshold', type=int, default=16,
                   help='Minimum fanout to consider (default: 16)')
    p.add_argument('--slack-threshold', type=float, default=1.0,
                   help='Maximum slack (ns) for timing-critical (default: 1.0)')
    p.add_argument('--min-regions', type=int, default=2,
                   help='Minimum clock regions spanned (default: 2)')
    p.add_argument('--max-replicas', type=int, default=50,
                   help='Maximum total replicas to create (default: 50)')
    p.add_argument('--out-tcl', default='/tmp/vtopt_replication.tcl',
                   help='Output Tcl replication script')
    p.add_argument('--out-json', default='/tmp/vtopt_replication.json',
                   help='Output JSON analysis report')
    args = p.parse_args()

    # Load data
    csv_path = Path(args.file)
    if not csv_path.exists():
        print(f"Netlist graph not found: {args.file}")
        print("Generate it in Vivado with: source tools/netlist_graph_export.tcl")
        sys.exit(1)

    print(f"\n=== Cell Replication Analysis ===")
    print(f"Input: {args.file}")

    df = pd.read_csv(args.file)
    print(f"Edges loaded: {len(df)}")

    # Find candidates
    candidates = find_replication_candidates(
        df,
        fanout_threshold=args.fanout_threshold,
        slack_threshold=args.slack_threshold,
        min_regions=args.min_regions,
    )

    print(f"\nCandidates found: {len(candidates)}")

    if not candidates:
        print("No replication candidates found.")
        print(f"  (No FFs with fanout >= {args.fanout_threshold} spanning >= {args.min_regions} regions)")
        sys.exit(0)

    # Print summary
    total_replicas = sum(c['n_replicas'] for c in candidates[:args.max_replicas])
    critical_count = sum(1 for c in candidates if c['is_critical'])

    print(f"  Timing-critical: {critical_count}")
    print(f"  Total replicas needed: {total_replicas}")

    print(f"\n  Top candidates:")
    print(f"  {'Cell':50s} {'Fanout':>7s} {'Regions':>8s} {'Slack':>8s} {'Replicas':>9s}")
    print(f"  {'-'*86}")

    for c in candidates[:15]:
        crit = '*' if c['is_critical'] else ' '
        regions_str = ','.join(sorted(c['sink_regions'].keys()))
        print(f"  {c['cell'][:50]:50s} {c['fanout']:7d} {c['n_regions']:8d} "
              f"{c['worst_slack']:7.3f}{crit} {c['n_replicas']:9d}")

    if len(candidates) > 15:
        print(f"  ... and {len(candidates) - 15} more")

    # Generate Tcl script
    generate_replication_tcl(candidates, args.out_tcl, max_replicas=args.max_replicas)
    print(f"\nTcl script: {args.out_tcl}")

    # Save JSON report
    report = {
        'total_candidates': len(candidates),
        'critical_candidates': critical_count,
        'total_replicas': total_replicas,
        'fanout_threshold': args.fanout_threshold,
        'slack_threshold': args.slack_threshold,
        'candidates': [{k: v for k, v in c.items() if k != 'sinks_per_region'}
                       for c in candidates],
    }

    with open(args.out_json, 'w') as f:
        json.dump(report, f, indent=2)
    print(f"JSON report: {args.out_json}")

    print(f"\nNext: source {args.out_tcl}  (in Vivado, after synth_design, BEFORE place_design)")


if __name__ == '__main__':
    main()
