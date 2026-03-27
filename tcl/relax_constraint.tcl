#============================================================================
# File:     tcl/relax_constraint.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Clock constraint relaxation hook — executed as
#   STEPS.ROUTE_DESIGN.TCL.PRE before route_design.
#
#   Removes the 200 ps extra setup uncertainty added by overconstrain.tcl.
#   The router then works against the full 5.0 ns budget, which is necessary
#   because the router has less freedom to avoid detours than the placer and
#   will become pessimistic with the tighter constraint in place.
#
# Usage:
#   Set as a step-level hook; do not source manually.
#   set_property STEPS.ROUTE_DESIGN.TCL.PRE tools/relax_constraint.tcl \
#       [get_runs impl_vtopt_0]
#============================================================================

set oc_ps 0.2   ;# Must match overconstrain.tcl

foreach ck [get_clocks -quiet] {
    # Reset to 0: lets Vivado use its internal jitter-only uncertainty.
    # Vivado Tcl does not support -add; set_clock_uncertainty 0 overrides
    # the user value set by overconstrain.tcl without altering the XDC period.
    set_clock_uncertainty -setup 0 $ck
}
puts "INFO \[relax_constraint\] Removed [expr {int($oc_ps * 1000)}] ps extra setup\
      uncertainty — router uses full timing budget."
