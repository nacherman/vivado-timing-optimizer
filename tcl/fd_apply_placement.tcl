#============================================================================
# File:     tcl/fd_apply_placement.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Wrapper that sources the auto-generated LOC constraints from
#   force_directed_refine.py.  Run BEFORE place_design to apply
#   force-directed placement guidance.
#
#   The LOC constraints are soft (IS_LOC_FIXED = FALSE) so Vivado's
#   placer can adjust slightly for legalization and local optimization.
#
# Usage (after synth_design, before place_design):
#   source tcl/fd_apply_placement.tcl
#   place_design -directive Explore
#
# Optional overrides:
#   set fd_placement_script "/tmp/vtopt_fd_placement.tcl"
#============================================================================

if {![info exists fd_placement_script]} {
    set fd_placement_script "/tmp/vtopt_fd_placement.tcl"
}

puts "INFO \[fd_apply_placement\] Applying force-directed placement constraints"

# ---- check design state ---------------------------------------------------
set design_status [get_property STATUS [current_design -quiet] -quiet]
if {$design_status eq ""} {
    puts "ERROR \[fd_apply_placement\] No design is open."
    return
}

# ---- source the auto-generated LOC constraints ----------------------------
if {![file exists $fd_placement_script]} {
    puts "ERROR \[fd_apply_placement\] Placement script not found: $fd_placement_script"
    puts "  Generate with:"
    puts "    python3 src/force_directed_refine.py \\"
    puts "      --graph /tmp/vtopt_netlist_graph.csv \\"
    puts "      --placement /tmp/vtopt_placement.csv \\"
    puts "      --out-tcl $fd_placement_script"
    return
}

puts "  Sourcing: $fd_placement_script"
source $fd_placement_script

puts "INFO \[fd_apply_placement\] Constraints applied."
puts "  Now run: place_design -directive Explore"
