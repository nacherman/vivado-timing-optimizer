#============================================================================
# File:     tcl/netlist_graph_export.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Exports the post-synthesis (or post-implementation) netlist as a CSV
#   edge-list suitable for graph analysis in Python.  Each row represents
#   a connection: source cell → sink cell via a net.
#
#   The export includes timing slack (when available), cell types, hierarchy
#   paths, placement coordinates (if placed), and fanout counts.  This data
#   feeds into graph_analyzer.py for clustering, criticality analysis, and
#   constraint generation.
#
#   Performance: iterates only nets with timing slack data (via
#   get_timing_paths) rather than all nets, reducing runtime from minutes
#   to seconds on typical designs.
#
# Usage (call with a design open — synthesized or implemented):
#   source tcl/netlist_graph_export.tcl
#
# Optional overrides:
#   set nge_output    "/tmp/vtopt_netlist_graph.csv"
#   set nge_max_paths 100000     ;# max timing paths to query
#   set nge_all_nets  0          ;# 1 = export ALL nets (slow), 0 = timing-annotated only
#============================================================================

if {![info exists nge_output]}    { set nge_output    "/tmp/vtopt_netlist_graph.csv" }
if {![info exists nge_max_paths]} { set nge_max_paths 100000 }
if {![info exists nge_all_nets]}  { set nge_all_nets  0 }

puts "INFO \[netlist_graph_export\] Exporting netlist graph to $nge_output"

set fh [open $nge_output w]
puts $fh "src_cell,src_type,src_hier,src_x,src_y,sink_cell,sink_type,sink_hier,sink_x,sink_y,net_name,fanout,slack_ns,is_carry,clock_domain"

# ---- helper: extract placement coordinates ---------------------------------
proc nge_get_coords {cell} {
    set site [get_property SITE $cell -quiet]
    if {$site eq "" || $site eq "{}"} {
        return [list -1 -1]
    }
    # Parse SLICE_X#Y# format
    if {[regexp {_X(\d+)Y(\d+)} $site -> x y]} {
        return [list $x $y]
    }
    return [list -1 -1]
}

# ---- helper: get hierarchy prefix (up to 2 levels) -------------------------
proc nge_get_hier {cell_name} {
    set parts [split $cell_name /]
    if {[llength $parts] <= 2} {
        return [join $parts /]
    }
    return [join [lrange $parts 0 1] /]
}

# ---- helper: check if cell is part of a CARRY chain ------------------------
proc nge_is_carry {cell} {
    set ref [get_property REF_NAME $cell -quiet]
    if {[regexp {CARRY} $ref]} { return 1 }
    return 0
}

# ---- helper: get clock domain of a cell ------------------------------------
proc nge_get_clock {cell} {
    set clk_pin [get_pins -of_objects $cell -filter {IS_CLOCK == 1} -quiet]
    if {[llength $clk_pin] == 0} { return "comb" }
    set clk_net [get_nets -of_objects [lindex $clk_pin 0] -quiet]
    if {[llength $clk_net] == 0} { return "unknown" }
    return [get_property NAME [lindex $clk_net 0]]
}

# ---- export timing-annotated nets ------------------------------------------
set exported_edges 0
set processed_nets {}

if {$nge_all_nets} {
    puts "INFO \[netlist_graph_export\] Exporting ALL nets (this may take a while)..."
    set all_nets [get_nets -hierarchical -filter {TYPE != POWER && TYPE != GROUND} -quiet]
    set total_nets [llength $all_nets]
    set net_idx 0

    foreach net $all_nets {
        incr net_idx
        if {$net_idx % 1000 == 0} {
            puts "  Progress: $net_idx / $total_nets nets"
        }

        set net_name [get_property NAME $net]

        # Get source pin
        set src_pins [get_pins -of_objects $net -filter {DIRECTION == OUT} -quiet]
        if {[llength $src_pins] == 0} { continue }
        set src_pin [lindex $src_pins 0]
        set src_cell [get_cells -of_objects $src_pin -quiet]
        if {[llength $src_cell] == 0} { continue }

        set src_name [get_property NAME $src_cell]
        set src_type [get_property REF_NAME $src_cell]
        set src_hier [nge_get_hier $src_name]
        lassign [nge_get_coords $src_cell] src_x src_y

        # Get sink pins
        set sink_pins [get_pins -of_objects $net -filter {DIRECTION == IN} -quiet]
        set fanout [llength $sink_pins]
        set is_carry [nge_is_carry $src_cell]

        foreach sink_pin $sink_pins {
            set sink_cell [get_cells -of_objects $sink_pin -quiet]
            if {[llength $sink_cell] == 0} { continue }

            set sink_name [get_property NAME $sink_cell]
            set sink_type [get_property REF_NAME $sink_cell]
            set sink_hier [nge_get_hier $sink_name]
            lassign [nge_get_coords $sink_cell] sink_x sink_y
            set clk [nge_get_clock $sink_cell]

            puts $fh "$src_name,$src_type,$src_hier,$src_x,$src_y,$sink_name,$sink_type,$sink_hier,$sink_x,$sink_y,$net_name,$fanout,999.0,$is_carry,$clk"
            incr exported_edges
        }
    }
} else {
    puts "INFO \[netlist_graph_export\] Exporting timing-annotated paths (max $nge_max_paths)..."

    # Get all timing paths and extract per-net slack
    set paths [get_timing_paths -max_paths $nge_max_paths -nworst 1 -quiet]
    set n_paths [llength $paths]
    puts "INFO \[netlist_graph_export\] Found $n_paths timing paths."

    set path_idx 0
    foreach path $paths {
        incr path_idx
        if {$path_idx % 5000 == 0} {
            puts "  Progress: $path_idx / $n_paths paths"
        }

        set slack [get_property SLACK $path]
        set path_cells [get_cells -of_objects $path -quiet]
        set path_nets  [get_nets  -of_objects $path -quiet]

        foreach net $path_nets {
            set net_name [get_property NAME $net]

            # Skip already-exported nets (deduplicate)
            if {[info exists processed_nets_arr($net_name)]} { continue }
            set processed_nets_arr($net_name) 1

            # Get source
            set src_pins [get_pins -of_objects $net -filter {DIRECTION == OUT} -quiet]
            if {[llength $src_pins] == 0} { continue }
            set src_cell [get_cells -of_objects [lindex $src_pins 0] -quiet]
            if {[llength $src_cell] == 0} { continue }

            set src_name [get_property NAME $src_cell]
            set src_type [get_property REF_NAME $src_cell]
            set src_hier [nge_get_hier $src_name]
            lassign [nge_get_coords $src_cell] src_x src_y

            # Get sinks
            set sink_pins [get_pins -of_objects $net -filter {DIRECTION == IN} -quiet]
            set fanout [llength $sink_pins]
            set is_carry [nge_is_carry $src_cell]

            foreach sink_pin $sink_pins {
                set sink_cell [get_cells -of_objects $sink_pin -quiet]
                if {[llength $sink_cell] == 0} { continue }

                set sink_name [get_property NAME $sink_cell]
                set sink_type [get_property REF_NAME $sink_cell]
                set sink_hier [nge_get_hier $sink_name]
                lassign [nge_get_coords $sink_cell] sink_x sink_y
                set clk [nge_get_clock $sink_cell]

                puts $fh "$src_name,$src_type,$src_hier,$src_x,$src_y,$sink_name,$sink_type,$sink_hier,$sink_x,$sink_y,$net_name,$fanout,$slack,$is_carry,$clk"
                incr exported_edges
            }
        }
    }
}

close $fh

puts "INFO \[netlist_graph_export\] Export complete."
puts "  Edges: $exported_edges"
puts "  File:  $nge_output"
