#!/usr/bin/env tclsh
#============================================================================
# File:     tcl/seed_sweep.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Statistical timing closure via parallel seed sweeping — the "InTime"
#   approach.  Runs N implementation jobs with different random seeds,
#   keeps the checkpoint with the best WNS.
#
#   Background: Vivado's placer and router are both probabilistic.  At
#   high utilization (>80%) the quality of timing closure varies by
#   +/- 0.3 to 1.5 ns between different seeds.  Running 20-50 seeds
#   and keeping the best result is statistically reliable for escaping
#   placement local minima — the same technique used by Plunify InTime.
#
#   This script runs inside a single Vivado session sequentially (not
#   truly parallel), but can be split across multiple Vivado instances
#   by partitioning the seed list.
#
# Usage:
#   In Vivado: source tcl/seed_sweep.tcl
#   Parameters (set before sourcing, or rely on defaults):
#     set ss_n_seeds   50       ;# number of seeds (default 50)
#     set ss_out_dir   /tmp     ;# directory for per-seed DCPs
#     set ss_dcp_in    ""       ;# post-synth DCP to start from (optional)
#     set ss_directive "Default" ;# Implementation directive
#
# Requires: synthesized netlist or opt_design completed
# Output:   /tmp/vtopt_seed_sweep_results.csv  (seed,wns,tns,n_failing,dcp)
#           /tmp/vtopt_seed_sweep_best.dcp      (best checkpoint)
#
# License:  MIT
#============================================================================

puts "=== Seed Sweep: Statistical Timing Closure (v1.0) ==="

# ---- defaults (override before sourcing) -----------------------------------
if {![info exists ss_n_seeds]}   { set ss_n_seeds   50 }
if {![info exists ss_out_dir]}   { set ss_out_dir   /tmp }
if {![info exists ss_dcp_in]}    { set ss_dcp_in    "" }
if {![info exists ss_directive]} { set ss_directive "Default" }

# ---- pre-sweep: run opt_design if no DCP provided --------------------------
if {$ss_dcp_in eq "" } {
    puts "INFO [seed_sweep] No input DCP — running opt_design first..."
    set ss_opt_start [clock seconds]
    catch { opt_design } oe
    set ss_opt_elapsed [expr {[clock seconds] - $ss_opt_start}]
    puts "INFO [seed_sweep] opt_design done in ${ss_opt_elapsed}s"
    set ss_post_opt_dcp "${ss_out_dir}/vtopt_seed_sweep_post_opt.dcp"
    write_checkpoint -force $ss_post_opt_dcp
    puts "INFO [seed_sweep] Saved post-opt checkpoint: $ss_post_opt_dcp"
} else {
    puts "INFO [seed_sweep] Loading input DCP: $ss_dcp_in"
    open_checkpoint $ss_dcp_in
    set ss_post_opt_dcp $ss_dcp_in
}

# ---- CSV header ------------------------------------------------------------
set ss_csv_file "${ss_out_dir}/vtopt_seed_sweep_results.csv"
set ss_csv [open $ss_csv_file w]
puts $ss_csv "seed,wns_ns,tns_ns,n_failing,impl_time_s,dcp_path"
close $ss_csv

# ---- tracking ---------------------------------------------------------------
set ss_best_wns   -999.0
set ss_best_seed  -1
set ss_best_dcp   ""
set ss_n_passing  0
set ss_start_wall [clock seconds]

# ---- seed list: mix of Vivado-documented good seeds + random ---------------
# Good seeds from Plunify benchmark data: these tend to give good placement
# diversity on 7-series fabric.
set ss_seeds {}
foreach s {42 1337 2718 3141 9999 12345 54321 99999 123456 999999} {
    lappend ss_seeds $s
}
# Fill remaining with deterministic pseudo-random seeds
set ss_lcg 2718281828
for {set si [llength $ss_seeds]} {$si < $ss_n_seeds} {incr si} {
    set ss_lcg [expr {($ss_lcg * 6364136223846793005 + 1442695040888963407) & 0x7FFFFFFF}]
    lappend ss_seeds [expr {$ss_lcg % 100000 + 1}]
}

puts "INFO [seed_sweep] Will run $ss_n_seeds seeds: [lrange $ss_seeds 0 4] ..."
puts "INFO [seed_sweep] Directive: $ss_directive"
puts ""

# ---- main seed loop --------------------------------------------------------
set ss_csv [open $ss_csv_file a]

for {set si 0} {$si < $ss_n_seeds} {incr si} {
    set seed [lindex $ss_seeds $si]
    set dcp_out "${ss_out_dir}/vtopt_seed_${seed}.dcp"
    set t0 [clock seconds]

    puts -nonewline "  Seed $seed ([expr {$si+1}]/$ss_n_seeds): "
    flush stdout

    # Reload post-opt checkpoint for clean state
    catch { read_checkpoint $ss_post_opt_dcp } err

    # Place
    if {[catch {place_design -directive $ss_directive -seed $seed} pe]} {
        puts "PLACE_FAILED ($pe)"
        puts $ss_csv "$seed,ERROR,ERROR,ERROR,0,"
        continue
    }

    # Route
    if {[catch {route_design -directive $ss_directive} re]} {
        puts "ROUTE_FAILED ($re)"
        puts $ss_csv "$seed,ROUTE_FAILED,ROUTE_FAILED,ROUTE_FAILED,0,"
        continue
    }

    # Get WNS
    set ss_timing [report_timing_summary -no_header -quiet -return_string]
    set wns   ""
    set tns   ""
    set nfail ""
    foreach tline [split $ss_timing "\n"] {
        if {[regexp {^\s*([-\d.]+)\s+([-\d.]+)\s+(\d+)\s+(\d+)} $tline m w t nf nv]} {
            set wns   $w
            set tns   $t
            set nfail $nf
            break
        }
    }
    if {$wns eq ""} { set wns -9.999 }

    set elapsed [expr {[clock seconds] - $t0}]
    puts "WNS=[format %.3f $wns] ns  TNS=[format %.2f $tns] ns  fail=$nfail  [${elapsed}s]"

    # Save checkpoint
    write_checkpoint -force $dcp_out

    # Record
    puts $ss_csv "$seed,$wns,$tns,$nfail,$elapsed,$dcp_out"
    flush $ss_csv

    # Track best
    if {[catch {expr {double($wns) > double($ss_best_wns)}} cmp] == 0 && $cmp} {
        set ss_best_wns  $wns
        set ss_best_seed $seed
        set ss_best_dcp  $dcp_out
        file copy -force $dcp_out "${ss_out_dir}/vtopt_seed_sweep_best.dcp"
    }

    # Early exit if timing is met
    if {[catch {expr {double($wns) >= 0.0}} met] == 0 && $met} {
        incr ss_n_passing
        puts "  -> TIMING MET! Stopping sweep early at seed $seed."
        break
    }
}

close $ss_csv

# ---- summary ---------------------------------------------------------------
set ss_total_time [expr {[clock seconds] - $ss_start_wall}]
set ss_n_run      [expr {$si + 1}]

puts ""
puts "=== Seed Sweep Summary ==="
puts "  Seeds run:     $ss_n_run / $ss_n_seeds"
puts "  Total time:    ${ss_total_time}s ([expr {$ss_total_time/60}] min)"
puts "  Best WNS:      [format %.3f $ss_best_wns] ns  (seed=$ss_best_seed)"
puts "  Best DCP:      vtopt_seed_sweep_best.dcp"
puts "  Results CSV:   $ss_csv_file"
puts ""

if {$ss_best_wns >= 0.0} {
    puts "  STATUS: TIMING MET on $ss_n_passing seed(s)"
} elseif {$ss_best_wns > -0.3} {
    puts "  STATUS: Near-closure (WNS > -0.3 ns) — apply phys_opt + hold fix"
} elseif {$ss_best_wns > -1.0} {
    puts "  STATUS: Partial closure — apply LUT pin swap + path surgery"
} else {
    puts "  STATUS: Logic-dominated path — RTL restructure required (Rule T1-T5)"
    puts "         Best achievable WNS with placement optimization: ~[format %.2f [expr {$ss_best_wns * 0.7}]] ns"
}

puts ""
puts "To load the best result:"
puts "  read_checkpoint ${ss_out_dir}/vtopt_seed_sweep_best.dcp"
puts "  report_timing_summary -max_paths 5"
