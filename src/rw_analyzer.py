#!/usr/bin/env python3
#============================================================================
# File:     src/rw_analyzer.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   RapidWright-based DCP analysis tool.  Uses RapidWright's Java API via
#   JPype to read Vivado design checkpoints and extract connectivity,
#   placement, and cell information faster than Vivado Tcl.
#
#   Capabilities:
#   - Read DCP and iterate cells/nets in the physical netlist
#   - Build connectivity graph directly from EDIF (faster than Tcl export)
#   - Compute cell-to-cell distances using site coordinates
#   - Export placement as CSV (alternative to fd_export_placement.tcl)
#   - Count resources by type and hierarchy
#
#   7-series limitations (verified):
#   - TimingModel: NOT available (UltraScale+ only)
#   - TimingGraph: NOT available
#   - RWRoute: MAY not work (7-series routing architecture differences)
#   - DesignTools: import may fail
#   - Device model, DCP I/O, Cell/Net/SiteInst: all WORK
#
# Usage:
#   python3 tools/rw_analyzer.py --dcp impl.dcp --action summary
#   python3 tools/rw_analyzer.py --dcp impl.dcp --action export-graph
#   python3 tools/rw_analyzer.py --dcp impl.dcp --action export-placement
#
# Requires: RapidWright (pip install rapidwright)
#============================================================================

import argparse
import json
import sys
from pathlib import Path
from collections import defaultdict


def init_rapidwright():
    """Initialize RapidWright JVM."""
    try:
        import rapidwright
        rapidwright.start_jvm()
        from com.xilinx.rapidwright.design import Design
        from com.xilinx.rapidwright.device import Device
        return True
    except ImportError:
        print("ERROR: RapidWright not installed.")
        print("  Install with: pip install rapidwright")
        return False
    except Exception as e:
        print(f"ERROR: Failed to start RapidWright JVM: {e}")
        return False


def analyze_dcp(dcp_path, action='summary', output_dir='/tmp'):
    """Analyze a Vivado DCP file using RapidWright.

    Args:
        dcp_path: path to the .dcp file
        action: 'summary', 'export-graph', 'export-placement', 'resources'
        output_dir: directory for output files
    """
    from com.xilinx.rapidwright.design import Design

    print(f"\nLoading DCP: {dcp_path}")
    design = Design.readCheckpoint(str(dcp_path))
    print(f"Design: {design.getName()}")
    print(f"Part: {design.getPartName()}")

    netlist = design.getNetlist()
    device = design.getDevice()

    if action == 'summary':
        _action_summary(design, netlist)
    elif action == 'export-graph':
        _action_export_graph(design, netlist, output_dir)
    elif action == 'export-placement':
        _action_export_placement(design, output_dir)
    elif action == 'resources':
        _action_resources(design, netlist)
    else:
        print(f"Unknown action: {action}")
        sys.exit(1)


def _action_summary(design, netlist):
    """Print design summary."""
    cells = design.getCells()
    nets = design.getNets()
    site_insts = design.getSiteInsts()

    print(f"\n=== Design Summary ===")
    print(f"  Cells: {len(list(cells))}")
    print(f"  Nets: {len(list(nets))}")
    print(f"  Site instances: {len(list(site_insts))}")

    # Count by type
    type_counts = defaultdict(int)
    for cell in design.getCells():
        cell_type = str(cell.getType())
        # Simplify type name
        if 'LUT' in cell_type:
            type_counts['LUT'] += 1
        elif 'FD' in cell_type or 'FF' in cell_type:
            type_counts['FF'] += 1
        elif 'CARRY' in cell_type:
            type_counts['CARRY'] += 1
        elif 'DSP' in cell_type:
            type_counts['DSP'] += 1
        elif 'RAM' in cell_type:
            type_counts['BRAM'] += 1
        elif 'BUF' in cell_type:
            type_counts['BUF'] += 1
        elif 'MUX' in cell_type:
            type_counts['MUX'] += 1
        elif 'SRL' in cell_type:
            type_counts['SRL'] += 1
        else:
            type_counts['OTHER'] += 1

    print(f"\n  Cell types:")
    for t in sorted(type_counts.keys()):
        print(f"    {t:10s}: {type_counts[t]}")

    # Count placed vs unplaced
    placed = 0
    unplaced = 0
    for si in design.getSiteInsts():
        if si.isPlaced():
            placed += 1
        else:
            unplaced += 1

    print(f"\n  Placement:")
    print(f"    Placed site instances: {placed}")
    print(f"    Unplaced site instances: {unplaced}")


def _action_export_graph(design, netlist, output_dir):
    """Export connectivity graph as CSV (faster than Vivado Tcl)."""
    output_path = Path(output_dir) / 'vtopt_rw_graph.csv'
    print(f"\nExporting graph to {output_path}")

    with open(output_path, 'w') as f:
        f.write('src_cell,src_type,sink_cell,sink_type,net_name,fanout\n')

        edge_count = 0
        for net in design.getNets():
            net_name = str(net.getName())

            # Skip clock and static nets
            if net.isStaticNet() or net.isClockNet():
                continue

            # Get source
            source = net.getSource()
            if source is None:
                continue

            src_cell = source.getCell()
            if src_cell is None:
                continue

            src_name = str(src_cell.getName())
            src_type = str(src_cell.getType())

            # Get sinks
            pins = net.getPins()
            fanout = 0
            for pin in pins:
                if pin.isOutPin():
                    continue
                fanout += 1

            for pin in pins:
                if pin.isOutPin():
                    continue
                sink_cell = pin.getCell()
                if sink_cell is None:
                    continue

                sink_name = str(sink_cell.getName())
                sink_type = str(sink_cell.getType())

                f.write(f'{src_name},{src_type},{sink_name},{sink_type},{net_name},{fanout}\n')
                edge_count += 1

    print(f"  Edges exported: {edge_count}")
    print(f"  File: {output_path}")


def _action_export_placement(design, output_dir):
    """Export placement as CSV."""
    output_path = Path(output_dir) / 'vtopt_rw_placement.csv'
    print(f"\nExporting placement to {output_path}")

    with open(output_path, 'w') as f:
        f.write('cell_name,cell_type,site_name,tile_name,x,y\n')

        cell_count = 0
        for cell in design.getCells():
            cell_name = str(cell.getName())
            cell_type = str(cell.getType())

            si = cell.getSiteInst()
            if si is None or not si.isPlaced():
                continue

            site = si.getSite()
            site_name = str(site.getName())
            tile = site.getTile()
            tile_name = str(tile.getName())

            # Extract coordinates from site name
            import re
            m = re.search(r'X(\d+)Y(\d+)', site_name)
            x = int(m.group(1)) if m else -1
            y = int(m.group(2)) if m else -1

            f.write(f'{cell_name},{cell_type},{site_name},{tile_name},{x},{y}\n')
            cell_count += 1

    print(f"  Cells exported: {cell_count}")
    print(f"  File: {output_path}")


def _action_resources(design, netlist):
    """Detailed resource utilization report."""
    print(f"\n=== Resource Utilization ===")

    # Count exact primitive types
    prim_counts = defaultdict(int)
    hier_counts = defaultdict(lambda: defaultdict(int))

    for cell in design.getCells():
        ptype = str(cell.getType())
        prim_counts[ptype] += 1

        # Extract hierarchy (top 2 levels)
        name = str(cell.getName())
        parts = name.split('/')
        hier = '/'.join(parts[:2]) if len(parts) > 1 else parts[0]
        hier_counts[hier][ptype] += 1

    print(f"\n  Primitive counts:")
    for ptype in sorted(prim_counts.keys()):
        print(f"    {ptype:20s}: {prim_counts[ptype]}")

    print(f"\n  Top hierarchy modules:")
    for hier in sorted(hier_counts.keys(),
                       key=lambda h: sum(hier_counts[h].values()), reverse=True)[:15]:
        total = sum(hier_counts[hier].values())
        print(f"    {hier[:50]:50s}: {total} cells")


def main():
    p = argparse.ArgumentParser(description='RapidWright DCP Analyzer')
    p.add_argument('--dcp', required=True, help='Path to Vivado .dcp file')
    p.add_argument('--action', default='summary',
                   choices=['summary', 'export-graph', 'export-placement', 'resources'],
                   help='Analysis action (default: summary)')
    p.add_argument('--output-dir', default='/tmp',
                   help='Output directory for exports')
    args = p.parse_args()

    if not Path(args.dcp).exists():
        print(f"DCP file not found: {args.dcp}")
        sys.exit(1)

    if not init_rapidwright():
        sys.exit(1)

    analyze_dcp(args.dcp, action=args.action, output_dir=args.output_dir)


if __name__ == '__main__':
    main()
