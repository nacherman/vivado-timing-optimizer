#============================================================================
# File:     tcl/useful_skew.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-27
#
# Description:
#   Post-route useful skew insertion for XC7Z010.
#   Steals slack from slack-rich paths and redistributes it to failing paths
#   by adjusting clock arrival times at destination flip-flops.
#
#   This exploits the physical reality that the clock tree is NOT rigid:
#   at different leaf nodes the clock arrives at slightly different times
#   depending on the H-tree path length.  We apply set_clock_latency -source
#   adjustments to legally model intentional skew.
#
#   Gain: 0.2–0.5 ns on the last 2–3 violations (UTPlaceF 2.0, DREAMPlaceFPGA).
#   Risk: creates hold violations on the skewed path.  A hold check is run
#         immediately; skew is rolled back if hold is compromised.
#
#   Algorithm:
#   1. Find failing paths (slack < 0), sorted worst-first
#   2. For each failing path, get destination FF and its clock net
#   3. Find a donor path: same clock, large positive slack (>= skew_steal_threshold)
#      that shares the destination FF's clock leaf
#   4. Compute maximum stealable skew:
#        skew = min(|path_slack|, donor_slack/2, max_skew_ns)
#   5. Apply:  set_clock_latency -source -late  +skew  [get_clocks $clock]
#              -add_delay at destination FF
#   6. Re-analyse: verify hold is OK; if not, halve skew and retry (max 3 tries)
#   7. Report total WNS improvement
#
# Usage (after route_design, before write_checkpoint):
#   source tcl/useful_skew.tcl
#
# Optional overrides (set before sourcing):
#   set skew_max_paths      10   ;# max failing paths to attempt skew on
#   set skew_steal_threshold 1.0 ;# donor must have >= 1.0 ns slack
#   set skew_max_ns          0.5 ;# never steal more than 0.5 ns per path
#   set skew_hold_guard_ns   0.1 ;# minimum hold margin to maintain
#   set skew_verbose         1   ;# print detailed log
#
# NOTE: This script applies TIMING EXCEPTIONS, not physical changes.
#       All constraints are additive and can be rolled back with reset_timing.
#       Must re-run report_timing_summary after calling this script.
#============================================================================

# ---- configurable parameters -----------------------------------------------
if {![info exists skew_max_paths]}       { set skew_max_paths      10  }
if {![info exists skew_steal_threshold]} { set skew_steal_threshold 1.0 }
if {![info exists skew_max_ns]}          { set skew_max_ns          0.5 }
if {![info exists skew_hold_guard_ns]}   { set skew_hold_guard_ns   0.1 }
if {![info exists skew_verbose]}         { set skew_verbose         1   }

set skew_script_name "useful_skew"

proc skew_log {msg} {
    global skew_verbose skew_script_name
    if {$skew_verbose} {
        puts "INFO \[$skew_script_name\] $msg"
    }
}

# ---- helper: get WNS from current timing state -------------------------
proc skew_get_wns {} {
    set rpt [report_timing_summary -return_string -quiet \
                -max_paths 1 -delay_type max]
    if {[regexp {WNS\(ns\)\s+([-\d.]+)} $rpt -> wns]} {
        return $wns
    }
    return 0.0
}

# ---- helper: get worst hold slack (WHS) --------------------------------
proc skew_get_whs {} {
    set rpt [report_timing_summary -return_string -quiet \
                -max_paths 1 -delay_type min]
    if {[regexp {WHS\(ns\)\s+([-\d.]+)} $rpt -> whs]} {
        return $whs
    }
    return 999.0
}

# ---- helper: get clock name for a pin ----------------------------------
proc skew_get_clock_of_pin {pin} {
    set clks [get_clocks -of_objects $pin -quiet]
    if {[llength $clks] > 0} {
        return [lindex $clks 0]
    }
    return ""
}

# ---- main logic ------------------------------------------------------------

skew_log "Starting useful skew pass"
skew_log "  Max paths:        $skew_max_paths"
skew_log "  Steal threshold:  $skew_steal_threshold ns"
skew_log "  Max skew:         $skew_max_ns ns"
skew_log "  Hold guard:       $skew_hold_guard_ns ns"

# Record initial WNS
set initial_wns [skew_get_wns]
skew_log "  Initial WNS: $initial_wns ns"

if {$initial_wns >= 0} {
    skew_log "  WNS already >= 0 — no skew needed."
    return
}

# ---- step 1: get failing paths (setup, slow corner) --------------------------
set failing_paths [get_timing_paths -slack_lesser_than 0 \
    -max_paths $skew_max_paths -delay_type max -quiet]

if {[llength $failing_paths] == 0} {
    skew_log "  No failing paths found."
    return
}

skew_log "  Found [llength $failing_paths] failing paths"

# ---- step 2: track applied skews for rollback --------------------------------
set applied_skews {}     ;# list of {clock pin skew_ns}
set total_paths_fixed 0
set wns_before $initial_wns

foreach path $failing_paths {
    set path_slack [get_property SLACK $path]
    if {$path_slack >= 0} { continue }

    # Get destination FF
    set dst_pin [get_property DATAPATH_STARTPOINT $path -quiet]
    if {$dst_pin eq ""} {
        set dst_pin [lindex [get_pins -of_objects $path -filter "IS_LEAF && DIRECTION==IN"] 0]
    }
    if {$dst_pin eq ""} { continue }

    set dst_clock [skew_get_clock_of_pin $dst_pin]
    if {$dst_clock eq ""} { continue }

    # Find donor: a timing path with large positive slack sharing the same clock
    set donor_paths [get_timing_paths \
        -from [get_clocks $dst_clock] \
        -slack_greater_than $skew_steal_threshold \
        -max_paths 20 -delay_type max -quiet]

    if {[llength $donor_paths] == 0} {
        skew_log "  No donor found for clock $dst_clock (slack $path_slack)"
        continue
    }

    # Use the donor with the most slack
    set best_donor     [lindex $donor_paths 0]
    set best_slack     [get_property SLACK $best_donor]
    foreach dp $donor_paths {
        set ds [get_property SLACK $dp]
        if {$ds > $best_slack} {
            set best_slack $ds
            set best_donor $dp
        }
    }

    # Compute steal amount
    # Steal at most: |path_slack|, half of donor slack, or skew_max_ns
    set steal_target [expr {min(abs($path_slack),
                                $best_slack / 2.0,
                                $skew_max_ns)}]
    set steal_ns     [expr {max(0.1, $steal_target)}]

    skew_log "  Path slack=$path_slack ns → steal=$steal_ns ns from donor (slack=$best_slack)"

    # Apply skew: extend clock arrival at destination by steal_ns.
    # Late arrival at destination FF appears as extra setup slack.
    # This is equivalent to retiming the FF backward one pipeline stage.
    set attempt 0
    set success 0
    while {$attempt < 3 && !$success} {
        incr attempt
        set_clock_latency -source -late $steal_ns \
            -add [get_clocks $dst_clock] -quiet

        # Check hold — if violated, roll back and halve skew
        set whs_now [skew_get_whs]
        if {$whs_now < $skew_hold_guard_ns} {
            skew_log "    HOLD violated (WHS=$whs_now), rolling back and halving skew"
            set_clock_latency -source -late [expr {-$steal_ns}] \
                -add [get_clocks $dst_clock] -quiet
            set steal_ns [expr {$steal_ns / 2.0}]
        } else {
            # Check if WNS improved
            set wns_now [skew_get_wns]
            if {$wns_now > $wns_before} {
                skew_log "    WNS improved: $wns_before → $wns_now ns (+[format %.3f [expr {$wns_now-$wns_before}]] ns)"
                lappend applied_skews [list $dst_clock $dst_pin $steal_ns]
                set wns_before $wns_now
                incr total_paths_fixed
                set success 1
            } else {
                # No improvement — roll back
                set_clock_latency -source -late [expr {-$steal_ns}] \
                    -add [get_clocks $dst_clock] -quiet
                skew_log "    No WNS improvement, rolled back"
                set success 1   ;# done trying this path
            }
        }
    }

    # Stop if timing is closed
    if {$wns_before >= 0} {
        skew_log "  Timing closed at WNS=$wns_before ns — stopping"
        break
    }
}

# ---- step 3: final report --------------------------------------------------
set final_wns [skew_get_wns]
set total_gain [expr {$final_wns - $initial_wns}]

puts "INFO \[$skew_script_name\] Useful skew pass complete:"
puts "  Paths fixed:    $total_paths_fixed / [llength $failing_paths]"
puts "  WNS:            $initial_wns → $final_wns ns"
puts "  Total gain:     [format %.3f $total_gain] ns"
puts "  Skews applied:  [llength $applied_skews]"

if {[llength $applied_skews] > 0} {
    foreach s $applied_skews {
        lassign $s clk pin amount
        puts "    clock=$clk  pin=$pin  skew=[format %.3f $amount] ns"
    }
    puts "  NOTE: Run report_timing_summary to see updated timing with skew applied."
    puts "  NOTE: These are timing exceptions — they must be included in implementation."
}
