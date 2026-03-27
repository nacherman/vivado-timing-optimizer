#============================================================================
# File:     tcl/timing_model_export.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Exports timing path features from a routed Vivado design for training
#   a Manhattan distance timing model.  Each row represents one inter-cell
#   connection on a timing path, with placement coordinates, cell types,
#   fanout, clock-region crossing, and the actual routed delay.
#
#   This data feeds into timing_model.py which trains a multivariate linear
#   regression:  delay = w1*dx + w2*dy + w3*fanout + w4*crosses_region + b
#
#   The trained model is exported as a Tcl expr formula for use by
#   critical_path_surgery.tcl (zero Python round-trip during surgery).
#
# Usage (call with a routed design open):
#   source tcl/timing_model_export.tcl
#
# Optional overrides:
#   set tme_output    "/tmp/vtopt_timing_training.csv"
#   set tme_max_paths 100000    ;# max timing paths to query
#   set tme_setup     1        ;# 1 = setup paths, 0 = hold paths
#============================================================================

if {![info exists tme_output]}    { set tme_output    "/tmp/vtopt_timing_training.csv" }
if {![info exists tme_max_paths]} { set tme_max_paths 100000 }
if {![info exists tme_setup]}     { set tme_setup     1 }

puts "INFO \[timing_model_export\] Exporting training data to $tme_output"
puts "  Max paths: $tme_max_paths"
if {$tme_setup} { puts "  Path type: setup" } else { puts "  Path type: hold" }

set fh [open $tme_output w]
puts $fh "src_cell,src_type,src_x,src_y,src_region,sink_cell,sink_type,sink_x,sink_y,sink_region,net_name,fanout,delta_x,delta_y,crosses_region,is_carry,path_slack_ns,net_delay_ns,logic_delay_ns,total_path_delay_ns"

# ---- helper: extract SLICE coordinates --------------------------------------
proc tme_get_coords {cell} {
    set site [get_property SITE $cell -quiet]
    if {$site eq "" || $site eq "{}"} {
        return [list -1 -1]
    }
    if {[regexp {_X(\d+)Y(\d+)} $site -> x y]} {
        return [list $x $y]
    }
    return [list -1 -1]
}

# ---- helper: determine clock region from Y coordinate ------------------------
# XC7Z010: 4 clock regions, HROW boundary at ~Y50
#   X0Y0 (Y0-49, X0-14), X1Y0 (Y0-49, X15-29)
#   X0Y1 (Y50-99, X0-14), X1Y1 (Y50-99, X15-29)
proc tme_get_region {x y} {
    if {$x < 0 || $y < 0} { return "unknown" }
    set rx [expr {$x >= 15 ? 1 : 0}]
    set ry [expr {$y >= 50 ? 1 : 0}]
    return "X${rx}Y${ry}"
}

# ---- helper: check if cell is CARRY primitive --------------------------------
proc tme_is_carry {cell} {
    set ref [get_property REF_NAME $cell -quiet]
    if {[regexp {CARRY} $ref]} { return 1 }
    return 0
}

# ---- helper: classify cell type for model features --------------------------
# Returns a simplified type category for ML encoding
proc tme_cell_category {ref_name} {
    if {[regexp {^LUT[1-6]} $ref_name]}  { return "LUT" }
    if {[regexp {^FD}       $ref_name]}  { return "FF" }
    if {[regexp {^CARRY}    $ref_name]}  { return "CARRY" }
    if {[regexp {^DSP}      $ref_name]}  { return "DSP" }
    if {[regexp {^RAM}      $ref_name]}  { return "BRAM" }
    if {[regexp {^SRL}      $ref_name]}  { return "SRL" }
    if {[regexp {^MUXF}     $ref_name]}  { return "MUX" }
    if {[regexp {^BUF}      $ref_name]}  { return "BUF" }
    return "OTHER"
}

# ---- main export loop -------------------------------------------------------
set exported_rows 0
set skipped_unplaced 0

if {$tme_setup} {
    set paths [get_timing_paths -max_paths $tme_max_paths -nworst 1 -setup -quiet]
} else {
    set paths [get_timing_paths -max_paths $tme_max_paths -nworst 1 -hold -quiet]
}

set n_paths [llength $paths]
puts "INFO \[timing_model_export\] Found $n_paths timing paths."

set path_idx 0
foreach path $paths {
    incr path_idx
    if {$path_idx % 5000 == 0} {
        puts "  Progress: $path_idx / $n_paths paths ($exported_rows rows exported)"
    }

    set path_slack [get_property SLACK $path]
    set path_delay [get_property DATAPATH_DELAY $path -quiet]
    if {$path_delay eq ""} { set path_delay 0.0 }

    # Get nets on this path with their delays
    set path_nets [get_nets -of_objects $path -quiet]

    foreach net $path_nets {
        set net_name [get_property NAME $net]

        # Get net route delay from the net's ROUTE_DELAY property.
        # This is the worst-case routed delay to any sink pin.
        set net_delay 0.0
        set logic_delay 0.0
        set rd [get_property ROUTE_DELAY $net -quiet]
        if {$rd ne "" && $rd ne "{}"} {
            set net_delay [expr {double($rd)}]
        }
        # Get logic delay from source cell's timing arc delay
        set src_pins_net [get_pins -of_objects $net -filter {DIRECTION == OUT} -quiet]
        if {[llength $src_pins_net] > 0} {
            set src_pin_obj [lindex $src_pins_net 0]
            set src_cell_obj [get_cells -of_objects $src_pin_obj -quiet]
            if {[llength $src_cell_obj] > 0} {
                set cell_delay [get_property DELAY $src_cell_obj -quiet]
                if {$cell_delay ne "" && $cell_delay ne "{}"} {
                    set logic_delay [expr {double($cell_delay)}]
                }
            }
        }

        # Get source cell
        set src_pins [get_pins -of_objects $net -filter {DIRECTION == OUT} -quiet]
        if {[llength $src_pins] == 0} { continue }
        set src_cell [get_cells -of_objects [lindex $src_pins 0] -quiet]
        if {[llength $src_cell] == 0} { continue }

        set src_name [get_property NAME $src_cell]
        set src_ref  [get_property REF_NAME $src_cell]
        set src_type [tme_cell_category $src_ref]
        lassign [tme_get_coords $src_cell] src_x src_y

        # Skip unplaced cells
        if {$src_x < 0} {
            incr skipped_unplaced
            continue
        }

        set src_region [tme_get_region $src_x $src_y]

        # Get sink cells
        set sink_pins [get_pins -of_objects $net -filter {DIRECTION == IN} -quiet]
        set fanout [llength $sink_pins]
        set is_carry [tme_is_carry $src_cell]

        foreach sink_pin $sink_pins {
            set sink_cell [get_cells -of_objects $sink_pin -quiet]
            if {[llength $sink_cell] == 0} { continue }

            set sink_name [get_property NAME $sink_cell]
            set sink_ref  [get_property REF_NAME $sink_cell]
            set sink_type [tme_cell_category $sink_ref]
            lassign [tme_get_coords $sink_cell] sink_x sink_y

            # Skip unplaced sinks
            if {$sink_x < 0} { continue }

            set sink_region [tme_get_region $sink_x $sink_y]

            # Compute features
            set delta_x [expr {abs($sink_x - $src_x)}]
            set delta_y [expr {abs($sink_y - $src_y)}]
            set crosses_region [expr {$src_region ne $sink_region ? 1 : 0}]

            puts $fh "$src_name,$src_type,$src_x,$src_y,$src_region,$sink_name,$sink_type,$sink_x,$sink_y,$sink_region,$net_name,$fanout,$delta_x,$delta_y,$crosses_region,$is_carry,$path_slack,$net_delay,$logic_delay,$path_delay"
            incr exported_rows
        }
    }
}

close $fh

puts ""
puts "INFO \[timing_model_export\] Export complete."
puts "  Rows exported:    $exported_rows"
puts "  Skipped (unplaced): $skipped_unplaced"
puts "  File:  $tme_output"
puts ""
puts "Next: python3 src/timing_model.py --file $tme_output"
