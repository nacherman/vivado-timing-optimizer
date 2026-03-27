#============================================================================
# File:     tcl/hold_fix.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Hold violation analyser.  After route_design, identifies WHS < 0 paths,
#   classifies as local or CDC, and writes candidate XDC constraints.
#
# Usage (after route_design):
#   source tcl/hold_fix.tcl
# Output:
#   /tmp/vtopt_hold_fixes.xdc  -- candidate constraints for review
#============================================================================

set out_xdc "/tmp/vtopt_hold_fixes.xdc"
set max_hold_paths 100

puts "INFO \[hold_fix\] Checking hold violations..."
set hold_paths [get_timing_paths -max_paths $max_hold_paths \
                    -slack_lesser_than 0 -hold -quiet]
set n_hold [llength $hold_paths]

if {$n_hold == 0} {
    puts "INFO \[hold_fix\] No hold violations found."
    return
}
puts "INFO \[hold_fix\] $n_hold hold-failing paths found."

set xdc_lines {}
set cdc_count   0
set local_count 0

foreach path $hold_paths {
    set slack    [get_property SLACK $path]
    set startclk [get_property STARTPOINT_CLOCK $path]
    set endclk   [get_property ENDPOINT_CLOCK   $path]
    set startpin [get_property STARTPOINT_PIN   $path]
    set endpin   [get_property ENDPOINT_PIN     $path]

    if {$startclk ne $endclk} {
        # CDC hold — needs false_path or max_delay with datapath_only
        lappend xdc_lines \
            "# CDC hold: $startclk -> $endclk  slack=${slack}ns"
        lappend xdc_lines \
            "set_max_delay -datapath_only -from \[get_clocks $startclk\]\
 -to \[get_clocks $endclk\] <period_ns>"
        incr cdc_count
    } else {
        # Local hold — router usually fixes these; flag if severe
        if {$slack < -0.200} {
            lappend xdc_lines \
                "# Severe local hold slack=${slack}ns: $startpin -> $endpin"
            lappend xdc_lines \
                "# Consider re-running route_design -directive AggressiveExplore"
        }
        incr local_count
    }
}

set fh [open $out_xdc w]
puts $fh "# vtopt hold_fix.tcl generated constraints"
puts $fh "# Review before applying — some may require period values"
foreach l $xdc_lines { puts $fh $l }
close $fh

puts "INFO \[hold_fix\] CDC hold paths  : $cdc_count"
puts "INFO \[hold_fix\] Local hold paths: $local_count"
puts "INFO \[hold_fix\] Candidate XDC   : $out_xdc"
