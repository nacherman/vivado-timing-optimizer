#============================================================================
# File:     tcl/phys_opt_loop.tcl
# Author:   Nils_Achermann
# Version:  1.1
# Date:     2026-03-26
#
# Description:
#   Post-placement phys_opt looping.  Repeatedly applies phys_opt_design
#   with three directives until WNS >= 0 or improvement stalls.
#
#   Three directives are cycled per iteration:
#     1. AggressiveExplore    — broad search, register retiming
#     2. Explore              — standard phys-opt (different algorithm path)
#     3. AggressiveExplore    — second pass often improves on the first
#
#   Loop terminates when:
#     - WNS >= 0.0 ns  (timing closed)
#     - TNS does not improve by more than 0.1 ns (convergence)
#     - Maximum iteration count reached ($max_loops, default 5)
#
#   Uses Tcl API (get_property SLACK) instead of report file parsing —
#   faster and immune to Vivado report format changes.
#
# Usage (call after place_design, before route_design):
#   source tcl/phys_opt_loop.tcl
#
# Optional overrides (set before sourcing):
#   set max_loops  8        ;# default 5
#   set wns_target 0.100    ;# default 0.0
#============================================================================

if {![info exists max_loops]}  { set max_loops  5   }
if {![info exists wns_target]} { set wns_target 0.0 }

set directives_list {AggressiveExplore Explore AggressiveExplore}
set tns_prev       ""
set wns_achieved   0

proc vtopt_get_wns_tns {} {
    # Read WNS/TNS via Tcl API — avoids parsing multi-line report text.
    set worst [get_timing_paths -max_paths 1 -slack_lesser_than 0 -quiet]
    if {[llength $worst] > 0} {
        set wns [expr {double([get_property SLACK $worst])}]
    } else {
        set best [get_timing_paths -max_paths 1 -quiet]
        set wns  [expr {[llength $best] > 0 ? double([get_property SLACK $best]) : 0.0}]
    }
    # TNS: sum of negative slacks across all violating paths (limited count)
    set vp  [get_timing_paths -max_paths 500 -slack_lesser_than 0 -quiet]
    set tns 0.0
    foreach p $vp { set tns [expr {$tns + double([get_property SLACK $p])} ] }
    return [list $wns $tns]
}

puts "INFO \[phys_opt_loop\] Starting phys_opt loop: max=$max_loops, target WNS>=${wns_target}"

for {set loop 0} {$loop < $max_loops} {incr loop} {
    puts "INFO \[phys_opt_loop\] --- Iteration [expr {$loop+1}]/$max_loops ---"

    foreach dir $directives_list {
        phys_opt_design -directive $dir
    }

    lassign [vtopt_get_wns_tns] wns_val tns_val
    puts "INFO \[phys_opt_loop\] Iter [expr {$loop+1}]: WNS=$wns_val  TNS=$tns_val"

    # Check closure
    if {$wns_val >= $wns_target} {
        puts "INFO \[phys_opt_loop\] Timing closed at WNS=$wns_val ns — stopping."
        set wns_achieved 1
        break
    }

    # Convergence check: use tolerance to avoid float equality trap.
    # Skip on first iteration to allow at least two passes.
    if {$loop > 0 && $tns_prev ne ""} {
        set improvement [expr {abs($tns_val - $tns_prev)}]
        if {$improvement < 0.1} {
            puts "INFO \[phys_opt_loop\] TNS converged (delta=${improvement} ns) — stopping."
            break
        }
    }
    set tns_prev $tns_val
}

if {$wns_achieved} {
    puts "INFO \[phys_opt_loop\] SUCCESS: timing closed."
} else {
    puts "WARNING \[phys_opt_loop\] Loop completed without closure. WNS=$wns_val"
    puts "  -> Proceed to route_design; post-route phys_opt may recover further slack."
}
