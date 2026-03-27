#============================================================================
# File:     tcl/overconstrain.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Clock over-constraining hook — executed by Vivado as a
#   STEPS.PLACE_DESIGN.TCL.PRE hook before place_design starts.
#
#   Adds 200 ps of additional setup uncertainty to every clock domain.
#   This tightens the timing budget seen by the placer without changing
#   the XDC clock period, forcing tighter cell clustering.  The relaxation
#   hook (relax_constraint.tcl) removes this extra uncertainty before
#   route_design so the router uses the true 5.0 ns window.
#
#   UG949 §I.5 recommendation: 4–5% margin injection during placement.
#   For a 200 MHz (5.0 ns) design, 200 ps = 4%.
#
# Usage:
#   Set as a step-level hook; do not source manually.
#   set_property STEPS.PLACE_DESIGN.TCL.PRE tools/overconstrain.tcl \
#       [get_runs impl_vtopt_0]
#============================================================================

set oc_ps 0.2   ;# 200 ps additional setup uncertainty

foreach ck [get_clocks -quiet] {
    # Vivado Tcl does not support -add; set an absolute setup uncertainty.
    # This tightens the budget seen by the placer.  relax_constraint.tcl
    # resets to 0 before route_design so the router uses the full window.
    set_clock_uncertainty -setup $oc_ps $ck
}
puts "INFO \[overconstrain\] Added [expr {int($oc_ps * 1000)}] ps setup uncertainty\
      to [llength [get_clocks -quiet]] clock(s) — placer sees tighter budget."
