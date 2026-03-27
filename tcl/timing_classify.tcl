#============================================================================
# File:     tcl/timing_classify.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Critical-path classifier.  After route_design, collects the worst N
#   failing paths and classifies each by dominant delay type:
#
#   ROUTING_DOMINATED  — routing fraction > 60% of total path delay
#   LOGIC_DOMINATED    — logic fraction   > 60% of total path delay
#   CARRY_ON_CE        — CARRY4 chain feeding a flip-flop CE pin
#   LUTRAM_ON_CTRL     — distributed RAM output on a control (CE/D) path
#   DSP_INPUT_PATH     — path ending at DSP48 A/B/C input
#
#   For each class, a fix recommendation is printed.
#
# Usage (call after route_design or open_run impl_1):
#   source tcl/timing_classify.tcl
#
# Output:
#   - Console summary
#   - /tmp/vtopt_timing_classify.csv
#============================================================================

if {![info exists tc_max_paths]}  { set tc_max_paths  200 }
if {![info exists tc_csv_file]}   { set tc_csv_file   "/tmp/vtopt_timing_classify.csv" }

puts "INFO \[timing_classify\] Collecting $tc_max_paths worst paths..."
set paths [get_timing_paths -max_paths $tc_max_paths -nworst 1 \
               -slack_lesser_than 0 -setup -quiet]

set n_paths [llength $paths]
if {$n_paths == 0} {
    puts "INFO \[timing_classify\] No failing paths — design meets timing."
    return
}
puts "INFO \[timing_classify\] $n_paths failing paths found."

# ---- classification counters ---------------------------------------------
set cnt_routing   0
set cnt_logic     0
set cnt_carry_ce  0
set cnt_lutram    0
set cnt_dsp       0
set cnt_other     0

set csv [open $tc_csv_file w]
puts $csv "slack_ns,wns_ns,logic_frac,routing_frac,class,fix_recommendation"

foreach path $paths {
    set slack      [get_property SLACK       $path]
    set logic_ns   [get_property LOGIC_DELAY $path]
    set route_ns   [get_property NET_DELAY   $path]
    set total_ns   [expr {$logic_ns + $route_ns}]
    if {$total_ns <= 0} { set total_ns 0.001 }

    set logic_frac [expr {$logic_ns / $total_ns}]
    set route_frac [expr {$route_ns / $total_ns}]

    # Inspect cells on path for patterns
    set path_cells [get_cells -of_objects $path -quiet]
    set cell_types [join [get_property REF_NAME $path_cells] " "]
    set endpoint   [get_property ENDPOINT_PIN $path]

    set class "OTHER"
    set fix   "Investigate manually"

    if {$route_frac > 0.60} {
        set class "ROUTING_DOMINATED"
        set fix   "Tighten pblock; try AltSpreadLogic_high directive"
        incr cnt_routing
    } elseif {$logic_frac > 0.60} {
        set class "LOGIC_DOMINATED"
        set fix   "Add pipeline register; apply T1-T5 RTL rules"
        incr cnt_logic
    }

    if {[regexp {CARRY4|CARRY8} $cell_types] && [regexp {CE} $endpoint]} {
        set class "CARRY_ON_CE"
        set fix   "Pre-register comparison result (Rule T2)"
        incr cnt_carry_ce
    }
    if {[regexp {RAM[0-9]+X[0-9]+|RAMD[0-9]+} $cell_types] && \
        [regexp {CE|D\[} $endpoint]} {
        set class "LUTRAM_ON_CTRL"
        set fix   "Use synchronous pre-registered read (Rule T1)"
        incr cnt_lutram
    }
    if {[regexp {DSP48} $endpoint]} {
        set class "DSP_INPUT_PATH"
        set fix   "Use AREG=1 on DSP A-input (Rule T4)"
        incr cnt_dsp
    }
    if {$class eq "OTHER"} { incr cnt_other }

    set lf [format "%.2f" $logic_frac]
    set rf [format "%.2f" $route_frac]
    puts $csv "[format %.3f $slack],[format %.3f $slack],$lf,$rf,$class,$fix"
}
close $csv

# ---- print top 5 ---------------------------------------------------------
puts "\n--- Top 5 failing paths ---"
set fh [open $tc_csv_file r]
gets $fh ;# skip header
set i 0
while {[gets $fh line] >= 0 && $i < 5} {
    puts "  $line"
    incr i
}
close $fh

# ---- classification summary and recommendations --------------------------
puts "\n--- Classification summary ($n_paths paths) ---"
puts [format "  %-20s %4d  Fix: Tighten pblock / AltSpreadLogic directive" \
      "ROUTING_DOMINATED" $cnt_routing]
puts [format "  %-20s %4d  Fix: Pipeline register / RTL restructure (T1-T5)" \
      "LOGIC_DOMINATED"   $cnt_logic]
puts [format "  %-20s %4d  Fix: Pre-register comparison (T2)" \
      "CARRY_ON_CE"       $cnt_carry_ce]
puts [format "  %-20s %4d  Fix: Synchronous pre-read (T1)" \
      "LUTRAM_ON_CTRL"    $cnt_lutram]
puts [format "  %-20s %4d  Fix: DSP AREG=1 (T4)" \
      "DSP_INPUT_PATH"    $cnt_dsp]
puts [format "  %-20s %4d" "OTHER" $cnt_other]
puts "\nFull results: $tc_csv_file"
