#============================================================================
# File:     tcl/fd_export_placement.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Exports current cell placement from Vivado as a CSV for the Python
#   force-directed placement refiner.  Each row contains a cell name,
#   type, SLICE site, coordinates, and whether the cell is fixed
#   (LOC constraint, CARRY4 chain member, DSP, BRAM).
#
# Usage (call with a placed design open):
#   source tcl/fd_export_placement.tcl
#
# Optional overrides:
#   set fdx_output "/tmp/vtopt_placement.csv"
#============================================================================

if {![info exists fdx_output]} { set fdx_output "/tmp/vtopt_placement.csv" }

puts "INFO \[fd_export_placement\] Exporting placement to $fdx_output"

set fh [open $fdx_output w]
puts $fh "cell_name,ref_type,category,site,x,y,is_fixed,is_carry,carry_chain_id,clock_domain"

# ---- helper: classify cell category ----------------------------------------
proc fdx_category {ref} {
    if {[regexp {^LUT[1-6]}  $ref]} { return "LUT" }
    if {[regexp {^FD}        $ref]} { return "FF" }
    if {[regexp {^CARRY}     $ref]} { return "CARRY" }
    if {[regexp {^DSP}       $ref]} { return "DSP" }
    if {[regexp {^RAM}       $ref]} { return "BRAM" }
    if {[regexp {^SRL}       $ref]} { return "SRL" }
    if {[regexp {^MUXF}      $ref]} { return "MUX" }
    if {[regexp {^[IO]BUF}   $ref]} { return "IOB" }
    if {[regexp {^BUF}       $ref]} { return "BUF" }
    return "OTHER"
}

# ---- helper: get clock domain of a cell ------------------------------------
proc fdx_get_clock {cell} {
    set clk_pin [get_pins -of_objects $cell -filter {IS_CLOCK == 1} -quiet]
    if {[llength $clk_pin] == 0} { return "comb" }
    set clk_net [get_nets -of_objects [lindex $clk_pin 0] -quiet]
    if {[llength $clk_net] == 0} { return "unknown" }
    return [get_property NAME [lindex $clk_net 0]]
}

# ---- identify CARRY4 chains ------------------------------------------------
puts "  Identifying CARRY4 chains..."
set carry_cells [get_cells -hierarchical -filter {REF_NAME =~ CARRY*} -quiet]
set carry_chain_map {}  ;# cell_name → chain_id
set chain_id 0

foreach cc $carry_cells {
    set cc_name [get_property NAME $cc]
    if {[dict exists $carry_chain_map $cc_name]} { continue }

    # Trace the chain: follow CI→CO connections
    set chain_members [list $cc_name]
    dict set carry_chain_map $cc_name $chain_id

    # Follow chain upward (CO → CI of next CARRY4)
    set current $cc
    while {1} {
        set co_pin [get_pins -of_objects $current -filter {REF_PIN_NAME == CO[3]} -quiet]
        if {[llength $co_pin] == 0} { break }
        set co_net [get_nets -of_objects $co_pin -quiet]
        if {[llength $co_net] == 0} { break }
        set ci_pins [get_pins -of_objects $co_net -filter {REF_PIN_NAME == CI} -quiet]
        if {[llength $ci_pins] == 0} { break }
        set next_cell [get_cells -of_objects [lindex $ci_pins 0] -quiet]
        if {[llength $next_cell] == 0} { break }
        set next_name [get_property NAME $next_cell]
        if {[dict exists $carry_chain_map $next_name]} { break }
        lappend chain_members $next_name
        dict set carry_chain_map $next_name $chain_id
        set current $next_cell
    }

    incr chain_id
}

puts "  Found $chain_id CARRY4 chains ([dict size $carry_chain_map] cells)"

# ---- export all placed cells -----------------------------------------------
set all_cells [get_cells -hierarchical -quiet]
set total [llength $all_cells]
set exported 0
set cell_idx 0

foreach cell $all_cells {
    incr cell_idx
    if {$cell_idx % 5000 == 0} {
        puts "  Progress: $cell_idx / $total cells"
    }

    set cell_name [get_property NAME $cell]
    set ref [get_property REF_NAME $cell]
    set category [fdx_category $ref]

    # Get placement
    set site [get_property SITE $cell -quiet]
    if {$site eq "" || $site eq "{}"} { continue }  ;# Skip unplaced

    set x -1
    set y -1
    if {[regexp {_X(\d+)Y(\d+)} $site -> x y]} {
        # OK
    }

    # Determine if fixed
    set is_fixed 0
    set is_loc_fixed [get_property IS_LOC_FIXED $cell -quiet]
    if {$is_loc_fixed eq "1" || $is_loc_fixed eq "TRUE"} { set is_fixed 1 }
    if {$category eq "DSP" || $category eq "BRAM" || $category eq "IOB"} { set is_fixed 1 }

    # CARRY4 info
    set is_carry 0
    set cc_id -1
    if {[dict exists $carry_chain_map $cell_name]} {
        set is_carry 1
        set cc_id [dict get $carry_chain_map $cell_name]
        set is_fixed 1  ;# CARRY chains are treated as immovable macro-nodes
    }

    # Clock domain
    set clk [fdx_get_clock $cell]

    puts $fh "$cell_name,$ref,$category,$site,$x,$y,$is_fixed,$is_carry,$cc_id,$clk"
    incr exported
}

close $fh

puts ""
puts "INFO \[fd_export_placement\] Export complete."
puts "  Cells exported: $exported (of $total total)"
puts "  CARRY4 chains:  $chain_id"
puts "  File:  $fdx_output"
