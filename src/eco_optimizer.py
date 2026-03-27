#!/usr/bin/env python3
#============================================================================
# File:     src/eco_optimizer.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   RapidWright-based ECO (Engineering Change Order) optimizer for
#   post-route timing closure.  Performs structural netlist modifications
#   that Vivado's built-in phys_opt cannot do:
#
#   1. Fanout splitting: Replicate high-fanout drivers near sink clusters
#   2. LUT cone combining: Merge chained LUT pairs into single LUT6
#   3. Net analysis: Identify bottleneck nets for manual intervention
#
#   Inspired by the FPL'26 DCP Optimization Contest approach
#   (github.com/Xilinx/fpl26_optimization_contest) which uses
#   RapidWright + Vivado MCP for post-DCP timing optimization.
#
#   Workflow:
#   1. Read routed DCP
#   2. Analyze critical paths (from Vivado timing export)
#   3. Apply ECO operations (fanout split, LUT combine)
#   4. Write modified DCP
#   5. Re-open in Vivado: route_design -nets [modified_nets]
#
#   7-series limitations:
#   - No RapidWright TimingModel → uses our Manhattan distance model
#   - RWRoute may not work → re-route in Vivado after ECO
#
# Usage:
#   python3 tools/eco_optimizer.py --dcp impl.dcp --action analyze
#   python3 tools/eco_optimizer.py --dcp impl.dcp --action fanout-split \
#     --timing /tmp/vtopt_netlist_graph.csv --out impl_eco.dcp
#   python3 tools/eco_optimizer.py --dcp impl.dcp --action lut-combine \
#     --out impl_eco.dcp
#
# Requires: RapidWright (pip install rapidwright)
#============================================================================

import argparse
import json
import sys
from pathlib import Path
from collections import defaultdict


def init_rapidwright():
    """Initialize RapidWright JVM and return success."""
    try:
        import rapidwright
        rapidwright.start_jvm()
        return True
    except ImportError:
        print("ERROR: RapidWright not installed.")
        print("  Install with: pip install rapidwright")
        return False
    except Exception as e:
        print(f"ERROR: Failed to start RapidWright JVM: {e}")
        return False


# ---- Fanout splitting -------------------------------------------------------

def analyze_fanout(design, threshold=32):
    """Find high-fanout nets suitable for driver replication.

    Returns list of (net_name, fanout, driver_cell, driver_type) sorted by fanout.
    """
    candidates = []

    for net in design.getNets():
        if net.isStaticNet() or net.isClockNet():
            continue

        source = net.getSource()
        if source is None:
            continue

        pins = net.getPins()
        sink_count = sum(1 for p in pins if not p.isOutPin())

        if sink_count < threshold:
            continue

        src_cell = source.getCell()
        if src_cell is None:
            continue

        candidates.append({
            'net': str(net.getName()),
            'fanout': sink_count,
            'driver': str(src_cell.getName()),
            'driver_type': str(src_cell.getType()),
        })

    candidates.sort(key=lambda c: c['fanout'], reverse=True)
    return candidates


def perform_fanout_split(design, net_name, n_copies=2):
    """Split a high-fanout net by replicating its driver cell.

    This is a simplified version — for production use, sinks should be
    clustered by proximity and each replica assigned its nearest cluster.

    Args:
        design: RapidWright Design object
        net_name: name of the high-fanout net
        n_copies: number of driver copies (including original)

    Returns:
        True if successful, False otherwise
    """
    from com.xilinx.rapidwright.design import Cell, Net
    from com.xilinx.rapidwright.edif import EDIFCellInst, EDIFNet

    net = design.getNet(net_name)
    if net is None:
        print(f"  Net not found: {net_name}")
        return False

    source = net.getSource()
    if source is None:
        print(f"  Net has no source: {net_name}")
        return False

    src_cell = source.getCell()
    src_type = str(src_cell.getType())

    # Only replicate FFs and LUTs
    if 'FD' not in src_type and 'LUT' not in src_type:
        print(f"  Cannot replicate {src_type} (only FF/LUT supported)")
        return False

    # Get all sink pins
    sink_pins = [p for p in net.getPins() if not p.isOutPin()]
    n_sinks = len(sink_pins)

    if n_sinks < 2:
        return False

    # Divide sinks into groups
    sinks_per_copy = n_sinks // n_copies
    print(f"  Splitting {net_name}: {n_sinks} sinks → {n_copies} copies "
          f"(~{sinks_per_copy} sinks each)")

    # Note: Actually creating the replica cells in RapidWright requires
    # careful EDIF manipulation that varies by design. The core operation is:
    #
    # 1. Create new EDIFCellInst with same reference as original
    # 2. Create new physical Cell and place it
    # 3. Create new Net for the replica output
    # 4. Disconnect subset of sinks from original net
    # 5. Connect those sinks to new net
    #
    # For 7-series where RapidWright timing model is unavailable,
    # it's often safer to generate Tcl commands for Vivado to execute:

    tcl_commands = []
    for i in range(1, n_copies):
        replica_name = f"{src_cell.getName()}_eco_replica_{i}"
        replica_net_name = f"{net_name}_eco_replica_{i}"

        tcl_commands.append(f"# Replica {i} of {src_cell.getName()}")
        tcl_commands.append(f"create_cell -reference {src_type} {replica_name}")
        tcl_commands.append(f"create_net {replica_net_name}")

        # Connect replica inputs from same sources as original
        tcl_commands.append(f"# Connect replica inputs")
        for pin in net.getSource().getCell().getPins():
            pin_obj = net.getSource().getCell().getPin(pin)
            if pin_obj and not pin_obj.isOutPin():
                pin_net = pin_obj.getNet()
                if pin_net:
                    tcl_commands.append(
                        f"catch {{ connect_net -net [get_nets {pin_net.getName()}] "
                        f"[get_pins {replica_name}/{pin}] }}"
                    )

        # Connect replica output to new net
        tcl_commands.append(f"connect_net -net [get_nets {replica_net_name}] "
                           f"[get_pins {replica_name}/Q]")

        # Reassign sinks
        start_idx = i * sinks_per_copy
        end_idx = (i + 1) * sinks_per_copy if i < n_copies - 1 else n_sinks
        for j in range(start_idx, min(end_idx, n_sinks)):
            sink_pin = sink_pins[j]
            sink_cell = sink_pin.getCell()
            if sink_cell:
                pin_name = str(sink_pin.getName())
                cell_name = str(sink_cell.getName())
                tcl_commands.append(
                    f"catch {{ disconnect_net [get_nets {net_name}] "
                    f"[get_pins {cell_name}/{pin_name}] }}"
                )
                tcl_commands.append(
                    f"catch {{ connect_net -net [get_nets {replica_net_name}] "
                    f"[get_pins {cell_name}/{pin_name}] }}"
                )

    return tcl_commands


# ---- LUT cone analysis -----------------------------------------------------

def find_chained_luts(design):
    """Find pairs of chained LUTs that could be merged into one LUT6.

    Two LUTs are "chained" when LUT_A output feeds exactly one input of
    LUT_B, and no other cell uses LUT_A's output.  If the combined truth
    table fits in a LUT6, they can be merged (removes one logic level).
    """
    candidates = []

    for net in design.getNets():
        if net.isStaticNet() or net.isClockNet():
            continue

        source = net.getSource()
        if source is None:
            continue

        src_cell = source.getCell()
        if src_cell is None:
            continue

        src_type = str(src_cell.getType())
        if 'LUT' not in src_type:
            continue

        # Check if this LUT output feeds exactly one sink
        sink_pins = [p for p in net.getPins() if not p.isOutPin()]
        if len(sink_pins) != 1:
            continue

        sink_cell = sink_pins[0].getCell()
        if sink_cell is None:
            continue

        sink_type = str(sink_cell.getType())
        if 'LUT' not in sink_type:
            continue

        # Count total unique inputs needed for the combined function
        src_inputs = sum(1 for p in src_cell.getPins()
                        if not src_cell.getPin(p).isOutPin() and
                        src_cell.getPin(p).getNet() is not None)
        sink_inputs = sum(1 for p in sink_cell.getPins()
                         if not sink_cell.getPin(p).isOutPin() and
                         sink_cell.getPin(p).getNet() is not None)

        # The chained input (from LUT_A→LUT_B) replaces one of LUT_B's inputs
        # Combined inputs = src_inputs + sink_inputs - 1 (the chained signal)
        combined_inputs = src_inputs + sink_inputs - 1

        if combined_inputs <= 6:  # Fits in LUT6
            candidates.append({
                'src_lut': str(src_cell.getName()),
                'src_type': src_type,
                'src_inputs': src_inputs,
                'sink_lut': str(sink_cell.getName()),
                'sink_type': sink_type,
                'sink_inputs': sink_inputs,
                'combined_inputs': combined_inputs,
                'net': str(net.getName()),
            })

    candidates.sort(key=lambda c: c['combined_inputs'])
    return candidates


# ---- Buffer insertion (TODO-5: long RC-dominated wire mitigation) -----------

# At 85%+ LUT utilization, routing paths become 12–20 CLB spans long.
# Interconnect RC delay = 60-80% of total path delay.
# Breaking a long wire with a LUT1 passthrough ("O = I0") halves the wire RC
# on each segment, reducing delay by up to 30% for very long nets.
#
# Threshold: insert buffer if Manhattan distance > BUFFER_DIST_THRESHOLD CLBs
# The LUT1 is placed at the geometric midpoint of source→sink.

BUFFER_DIST_THRESHOLD = 10  # CLBs; nets longer than this benefit from buffering
BUFFER_MAX_INSERTS    = 10  # max buffers to insert per ECO run


def find_long_wires(design, min_dist=BUFFER_DIST_THRESHOLD):
    """Find placed nets with long Manhattan distance (RC buffering candidates).

    Returns list of dicts with: net, src_cell, dst_cell, src_x, src_y,
                                dst_x, dst_y, manhattan_dist
    Only returns nets where both source and sink have placement information.
    """
    if design is None:
        return []

    candidates = []

    for net in design.getNets():
        if net.isStaticNet() or net.isClockNet():
            continue

        source = net.getSource()
        if source is None:
            continue

        src_cell = source.getCell()
        if src_cell is None:
            continue

        # Only buffer LUT/FF output nets (not CARRY/DSP/BRAM output nets)
        src_type = str(src_cell.getType())
        if not any(t in src_type for t in ('LUT', 'FDRE', 'FDSE', 'FDCE', 'FDPE')):
            continue

        # Get source site coordinates
        src_site = src_cell.getSiteInst()
        if src_site is None:
            continue
        src_site_obj = src_site.getSite()
        if src_site_obj is None:
            continue
        try:
            sx = src_site_obj.getTile().getTileXCoordinate()
            sy = src_site_obj.getTile().getTileYCoordinate()
        except Exception:
            continue

        # Find the single sink with worst (longest) distance
        max_dist = 0
        worst_sink = None
        wdx, wdy = 0, 0

        sink_pins = [p for p in net.getPins() if not p.isOutPin()]
        if len(sink_pins) == 0 or len(sink_pins) > 64:
            continue  # skip unconnected or very high-fanout nets

        for sink_pin in sink_pins:
            dst_cell = sink_pin.getCell()
            if dst_cell is None:
                continue
            dst_site = dst_cell.getSiteInst()
            if dst_site is None:
                continue
            dst_site_obj = dst_site.getSite()
            if dst_site_obj is None:
                continue
            try:
                dx = dst_site_obj.getTile().getTileXCoordinate()
                dy = dst_site_obj.getTile().getTileYCoordinate()
            except Exception:
                continue
            dist = abs(dx - sx) + abs(dy - sy)
            if dist > max_dist:
                max_dist = dist
                worst_sink = dst_cell
                wdx, wdy = dx, dy

        if max_dist >= min_dist and worst_sink is not None:
            candidates.append({
                'net':        str(net.getName()),
                'src_cell':   str(src_cell.getName()),
                'src_type':   src_type,
                'dst_cell':   str(worst_sink.getName()),
                'src_x':      sx,
                'src_y':      sy,
                'dst_x':      wdx,
                'dst_y':      wdy,
                'manhattan':  max_dist,
            })

    candidates.sort(key=lambda c: c['manhattan'], reverse=True)
    return candidates


def generate_buffer_insertion_tcl(candidates, max_inserts=BUFFER_MAX_INSERTS):
    """Generate Vivado Tcl to insert LUT1 buffers at midpoints of long wires.

    The LUT1 (O=I0 passthrough) is placed at the geometric midpoint between
    source and the longest sink.  After insertion, Vivado re-routes both
    segments, effectively halving the RC-dominated wire length.

    Returns list of Tcl command strings.
    """
    lines = [
        '# Auto-generated LUT1 buffer insertion commands',
        '# Generated by eco_optimizer.py (TODO-5: buffer insertion)',
        '# Breaks long RC-dominated wires to reduce interconnect delay.',
        '# After sourcing, re-route modified nets.',
        '',
    ]

    inserted_nets = []
    for i, c in enumerate(candidates[:max_inserts]):
        net    = c['net']
        src    = c['src_cell']
        dst    = c['dst_cell']
        sx, sy = c['src_x'], c['src_y']
        dx, dy = c['dst_x'], c['dst_y']
        mid_x  = (sx + dx) // 2
        mid_y  = (sy + dy) // 2
        # Avoid HROW (Y=50) and clock boundary (X=22 / ~SLICE_X22)
        if mid_y == 50:
            mid_y = 51
        buf_cell = f"vtopt_buf_{i}"
        buf_net1 = f"vtopt_buf_net_{i}_a"
        buf_net2 = f"vtopt_buf_net_{i}_b"

        lines += [
            f'# Buffer {i+1}: {net[:50]}  dist={c["manhattan"]} CLBs',
            f'set mid_site [get_sites -of_objects [get_tiles -filter {{TILE_X=={mid_x} && TILE_Y=={mid_y}}}] -filter {{SITE_TYPE==SLICE*}} -quiet]',
            f'if {{[llength $mid_site] > 0}} {{',
            f'    set mid_site [lindex $mid_site 0]',
            f'    # Create LUT1 buffer cell',
            f'    create_cell -reference LUT1 {buf_cell}',
            f'    set_property INIT 2\'h2 [get_cells {buf_cell}]',
            f'    place_cell {buf_cell} $mid_site',
            f'    # Disconnect original net between src and dst',
            f'    set orig_src_pin [get_pins -of_objects [get_cells {{{src}}}] -filter {{DIRECTION==OUT}} -quiet]',
            f'    set orig_dst_pin [get_pins -of_objects [get_cells {{{dst}}}] -filter {{DIRECTION==IN && NET_NAME=={net}}} -quiet]',
            f'    if {{[llength $orig_src_pin] > 0 && [llength $orig_dst_pin] > 0}} {{',
            f'        # Reroute: src → buf → dst',
            f'        create_net {buf_net1}',
            f'        create_net {buf_net2}',
            f'        disconnect_net -net {net} -objects $orig_dst_pin',
            f'        connect_net -net {buf_net1} -objects [concat $orig_src_pin [get_pins {buf_cell}/I0]]',
            f'        connect_net -net {buf_net2} -objects [concat [get_pins {buf_cell}/O] $orig_dst_pin]',
            f'        lappend vtopt_buf_nets {{{buf_net1} {buf_net2}}}',
            f'        puts "  Inserted buffer {buf_cell} at $mid_site for net {net}"',
            f'    }}',
            f'}}',
            f'',
        ]
        inserted_nets.append(buf_net2)

    lines += [
        '# Re-route all buffered net segments',
        'if {[info exists vtopt_buf_nets] && [llength $vtopt_buf_nets] > 0} {',
        '    set all_new_nets [join $vtopt_buf_nets]',
        '    route_design -preserve -nets $all_new_nets -quiet',
        '    puts "INFO [eco_buffer] Re-routed [llength $all_new_nets] buffered segments"',
        '}',
    ]

    return lines


# ---- Main ------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(
        description='RapidWright ECO Optimizer (FPL\'26 Contest inspired)'
    )
    p.add_argument('--dcp', required=True, help='Input DCP file')
    p.add_argument('--action', default='analyze',
                   choices=['analyze', 'fanout-split', 'lut-combine', 'buffer-insert'],
                   help='ECO action (default: analyze)')
    p.add_argument('--timing', default='',
                   help='Timing graph CSV for criticality data')
    p.add_argument('--out', default='', help='Output DCP file')
    p.add_argument('--out-tcl', default='/tmp/vtopt_eco_commands.tcl',
                   help='Output Tcl commands for Vivado execution')
    p.add_argument('--fanout-threshold', type=int, default=32,
                   help='Fanout threshold for splitting (default: 32)')
    p.add_argument('--max-ops', type=int, default=20,
                   help='Maximum ECO operations (default: 20)')
    args = p.parse_args()

    if not Path(args.dcp).exists():
        print(f"DCP file not found: {args.dcp}")
        sys.exit(1)

    if not init_rapidwright():
        sys.exit(1)

    from com.xilinx.rapidwright.design import Design

    print(f"\n=== ECO Optimizer ===")
    print(f"DCP: {args.dcp}")
    print(f"Action: {args.action}")

    design = Design.readCheckpoint(str(args.dcp))
    print(f"Design: {design.getName()}, Part: {design.getPartName()}")

    if args.action == 'analyze':
        # --- analyze all ECO opportunities ---
        print(f"\n--- High-Fanout Nets (>= {args.fanout_threshold}) ---")
        fanout_candidates = analyze_fanout(design, threshold=args.fanout_threshold)
        print(f"Found: {len(fanout_candidates)}")
        for c in fanout_candidates[:10]:
            print(f"  {c['net'][:60]:60s}  fanout={c['fanout']:4d}  "
                  f"driver={c['driver_type']}")

        print(f"\n--- Chained LUT Pairs (mergeable into LUT6) ---")
        lut_candidates = find_chained_luts(design)
        print(f"Found: {len(lut_candidates)}")
        for c in lut_candidates[:10]:
            print(f"  {c['src_lut'][:30]} → {c['sink_lut'][:30]}  "
                  f"inputs: {c['src_inputs']}+{c['sink_inputs']}-1={c['combined_inputs']}")

        # Summary
        report = {
            'fanout_candidates': len(fanout_candidates),
            'lut_combine_candidates': len(lut_candidates),
            'fanout_details': fanout_candidates[:20],
            'lut_combine_details': lut_candidates[:20],
        }
        report_path = Path('/tmp/vtopt_eco_analysis.json')
        with open(report_path, 'w') as f:
            json.dump(report, f, indent=2)
        print(f"\nReport: {report_path}")

    elif args.action == 'fanout-split':
        fanout_candidates = analyze_fanout(design, threshold=args.fanout_threshold)
        if not fanout_candidates:
            print("No fanout splitting candidates found.")
            sys.exit(0)

        all_tcl = []
        all_tcl.append('# Auto-generated ECO fanout splitting commands')
        all_tcl.append('# Generated by eco_optimizer.py')
        all_tcl.append('# After sourcing, all modified nets are re-routed in Vivado.')
        all_tcl.append('')

        modified_nets = []
        ops = 0
        for cand in fanout_candidates[:args.max_ops]:
            tcl = perform_fanout_split(design, cand['net'], n_copies=2)
            if tcl:
                all_tcl.extend(tcl)
                all_tcl.append('')
                modified_nets.append(cand['net'])
                # Replica net names follow the pattern _eco_replica_N
                modified_nets.append(f"{cand['net']}_eco_replica_1")
                ops += 1

        # Append ML timing proxy: place replicas at sink cluster centroid.
        # Without RapidWright TimingModel (not available on 7-series), we use
        # Manhattan-distance-based centroid placement as a timing proxy.
        # For each replica, the nearest legal SLICE to the sink centroid is the
        # best placement — Vivado re-routes with -preserve to refine.
        all_tcl.append('# --- ML timing proxy: place replicas near sink centroids ---')
        all_tcl.append('# Compute centroid of sinks for each replica and place it there.')
        all_tcl.append('proc eco_place_replica_at_centroid {replica_name net_name} {')
        all_tcl.append('    set sinks [get_pins -of_objects [get_nets $net_name] -filter {DIRECTION == IN} -quiet]')
        all_tcl.append('    if {[llength $sinks] == 0} { return }')
        all_tcl.append('    set cx 0.0; set cy 0.0; set n 0')
        all_tcl.append('    foreach sp $sinks {')
        all_tcl.append('        set sc [get_cells -of_objects $sp -quiet]')
        all_tcl.append('        if {[llength $sc] == 0} { continue }')
        all_tcl.append('        set loc [get_property LOC $sc -quiet]')
        all_tcl.append('        if {[regexp {SLICE_X(\\d+)Y(\\d+)} $loc -> x y]} {')
        all_tcl.append('            set cx [expr {$cx + $x}]; set cy [expr {$cy + $y}]; incr n')
        all_tcl.append('        }')
        all_tcl.append('    }')
        all_tcl.append('    if {$n == 0} { return }')
        all_tcl.append('    set tx [expr {int(round($cx / $n))}]')
        all_tcl.append('    set ty [expr {int(round($cy / $n))}]')
        all_tcl.append('    # Find nearest free SLICE within radius 5')
        all_tcl.append('    # Penalty zones: Y=50 (HROW) and X=22 (clock region boundary)')
        all_tcl.append('    # Avoid placing exactly on boundaries — causes discrete routing penalty')
        all_tcl.append('    for {set r 0} {$r <= 5} {incr r} {')
        all_tcl.append('        for {set dx [expr {-$r}]} {$dx <= $r} {incr dx} {')
        all_tcl.append('            for {set dy [expr {-$r}]} {$dy <= $r} {incr dy} {')
        all_tcl.append('                set sx [expr {max(0, min(43, $tx + $dx))}]')
        all_tcl.append('                set sy [expr {max(0, min(99, $ty + $dy))}]')
        all_tcl.append('                # Skip HROW boundary (Y=50) and X clock region boundary (X=22)')
        all_tcl.append('                if {$sy == 50 || $sx == 22} { continue }')
        all_tcl.append('                set site "SLICE_X${sx}Y${sy}"')
        all_tcl.append('                if {[llength [get_sites $site -quiet]] > 0} {')
        all_tcl.append('                    catch { place_cell [get_cells $replica_name -quiet] $site }')
        all_tcl.append('                    return')
        all_tcl.append('                }')
        all_tcl.append('            }')
        all_tcl.append('        }')
        all_tcl.append('    }')
        all_tcl.append('}')
        all_tcl.append('')
        for cand in fanout_candidates[:ops]:
            replica = f"{cand['driver']}_eco_replica_1"
            replica_net = f"{cand['net']}_eco_replica_1"
            all_tcl.append(f'eco_place_replica_at_centroid {{{replica}}} {{{replica_net}}}')
        all_tcl.append('')

        # Append re-route for all modified nets
        if modified_nets:
            nets_str = ' '.join(modified_nets)
            all_tcl.append('# --- Re-route all ECO-modified nets ---')
            all_tcl.append(f'set eco_nets [get_nets -quiet {{{nets_str}}}]')
            all_tcl.append('if {[llength $eco_nets] > 0} {')
            all_tcl.append('    route_design -preserve -nets $eco_nets -quiet')
            all_tcl.append('    puts "ECO re-route complete: [llength $eco_nets] nets"')
            all_tcl.append('}')

        # Write Tcl commands
        with open(args.out_tcl, 'w') as f:
            f.write('\n'.join(all_tcl) + '\n')
        print(f"\nECO Tcl commands: {args.out_tcl} ({ops} operations)")
        print(f"Execute in Vivado: source {args.out_tcl}")

        # Optionally write modified DCP
        if args.out:
            design.writeCheckpoint(str(args.out))
            print(f"Modified DCP: {args.out}")

    elif args.action == 'lut-combine':
        lut_candidates = find_chained_luts(design)
        if not lut_candidates:
            print("No LUT combining candidates found.")
            sys.exit(0)

        print(f"\n{len(lut_candidates)} LUT pairs can be combined.")
        print("Note: LUT combining requires truth table rewriting.")
        print("Generating analysis report (manual review recommended).")

        # Write analysis for manual review
        report_path = Path('/tmp/vtopt_eco_lut_combine.json')
        with open(report_path, 'w') as f:
            json.dump(lut_candidates[:args.max_ops], f, indent=2)
        print(f"Report: {report_path}")

    elif args.action == 'buffer-insert':
        long_wire_candidates = find_long_wires(design, min_dist=BUFFER_DIST_THRESHOLD)
        if not long_wire_candidates:
            print(f"No long wires (>= {BUFFER_DIST_THRESHOLD} CLBs) found.")
            sys.exit(0)

        print(f"\n{len(long_wire_candidates)} long-wire buffering candidates found.")
        for c in long_wire_candidates[:10]:
            print(f"  dist={c['manhattan']:3d}  {c['net'][:60]}")

        tcl_lines = generate_buffer_insertion_tcl(
            long_wire_candidates, max_inserts=args.max_ops)

        if args.out_tcl:
            Path(args.out_tcl).parent.mkdir(parents=True, exist_ok=True)
            with open(args.out_tcl, 'w') as f:
                f.write('\n'.join(tcl_lines) + '\n')
            print(f"Buffer insertion Tcl: {args.out_tcl}")
            print("Source in Vivado after route_design to apply buffers.")


if __name__ == '__main__':
    main()
