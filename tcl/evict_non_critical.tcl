#============================================================================
# File:     tcl/evict_non_critical.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Congestion-driven eviction ("anti-pblock") for high-utilization designs.
#   Forces non-critical slow-domain logic (100 MHz AXI registers, SPI master,
#   UART, debug) to the edges of the die, freeing central routing resources
#   for the timing-critical 200 MHz datapath.
#
#   At >80% LUT utilization, central routing tracks become the bottleneck.
#   By physically separating non-critical logic from the critical datapath,
#   the placer and router have more freedom to optimize timing on the paths
#   that matter.
#
#   The eviction region is configurable via $evict_region (default: leftmost
#   5 SLICE columns across the full die height).
#
# Usage (call after open_run synth_1, before place_design):
#   source tcl/evict_non_critical.tcl
#
# Optional overrides (set before sourcing):
#   set evict_patterns {*awg_registers* *spi_master* *uart*}
#   set evict_region   {SLICE_X38Y0:SLICE_X43Y99}
#   set evict_soft     0       ;# 0 = IS_SOFT FALSE (default), 1 = soft
#
# NOTE: *debug* and *status* are intentionally excluded — these names match
#       200 MHz critical datapath registers in the UFIS_NA design.
# NOTE: evict_region is dynamically chosen based on I/O pin locations.
#       If SPI/UART ports exist and are on the left die edge (Bank 34, X < 22),
#       we evict to the left-adjacent region (X5:X10) to keep logic near its I/O.
#       If ports are right-side or absent (PS/MIO), we evict to X38:X43.
#       IS_SOFT FALSE is required — IS_SOFT TRUE at >80% util allows cells
#       to overflow back to center, defeating the eviction constraint.
#============================================================================

# ---- configurable parameters -----------------------------------------------
if {![info exists evict_patterns]} {
    set evict_patterns {*awg_registers* *spi_master* *uart*}
}
if {![info exists evict_soft]} {
    set evict_soft 0
}

set evict_pb_name "pb_evict_non_critical"

# ---- auto-detect eviction region from I/O pin locations --------------------
if {![info exists evict_region]} {
    # Query SPI/UART ports to determine which die edge their bank is on.
    # If PL I/O pins exist, anchor logic to the same die edge.
    set io_ports [concat \
        [get_ports "*spi*"  -quiet] \
        [get_ports "*uart*" -quiet] \
        [get_ports "*serial*" -quiet]]
    set bank_x_sum 0
    set bank_x_count 0
    foreach port $io_ports {
        set pkg_pin [get_property PACKAGE_PIN $port -quiet]
        if {$pkg_pin ne ""} {
            set site [get_sites -of_objects [get_package_pins $pkg_pin -quiet] -quiet]
            if {[regexp {_X(\d+)Y} $site -> sx]} {
                set bank_x_sum [expr {$bank_x_sum + $sx}]
                incr bank_x_count
            }
        }
    }
    if {$bank_x_count > 0 && [expr {$bank_x_sum / $bank_x_count}] < 22} {
        # I/O pins are on the left (X < 22) — evict to left-adjacent columns
        # that don't overlap with BRAM columns X0/X1 (use X5:X10)
        set evict_region "SLICE_X5Y0:SLICE_X10Y99"
        puts "INFO \[evict_non_critical\] I/O-aware: left-side ports detected → evict_region=$evict_region"
    } else {
        # No PL I/O detected (PS/MIO interface) or right-side pins → use right edge
        set evict_region "SLICE_X38Y0:SLICE_X43Y99"
        puts "INFO \[evict_non_critical\] No left-side PL I/O detected → evict_region=$evict_region"
    }
}

# ---- collect non-critical cells ---------------------------------------------
puts "INFO \[evict_non_critical\] Scanning for non-critical logic..."
set all_evict_cells {}
foreach pat $evict_patterns {
    set matched [get_cells -hierarchical -filter "NAME =~ $pat" -quiet]
    set n [llength $matched]
    if {$n > 0} {
        puts "  Pattern '$pat': $n cells"
        foreach c $matched { lappend all_evict_cells $c }
    }
}

# Deduplicate (a cell might match multiple patterns)
set all_evict_cells [lsort -unique $all_evict_cells]
set total [llength $all_evict_cells]

if {$total == 0} {
    puts "INFO \[evict_non_critical\] No non-critical cells found — nothing to evict."
    return
}

puts "INFO \[evict_non_critical\] Total cells to evict: $total"

# ---- delete existing eviction pblock if present -----------------------------
if {[llength [get_pblocks $evict_pb_name -quiet]] > 0} {
    delete_pblock [get_pblocks $evict_pb_name]
    puts "INFO \[evict_non_critical\] Deleted existing pblock $evict_pb_name"
}

# ---- create eviction pblock ------------------------------------------------
create_pblock $evict_pb_name
add_cells_to_pblock [get_pblocks $evict_pb_name] $all_evict_cells
resize_pblock [get_pblocks $evict_pb_name] -add $evict_region

if {$evict_soft} {
    set_property IS_SOFT TRUE [get_pblocks $evict_pb_name]
    puts "INFO \[evict_non_critical\] Pblock is SOFT (cells may overflow if region is full)"
} else {
    set_property IS_SOFT FALSE [get_pblocks $evict_pb_name]
    puts "INFO \[evict_non_critical\] Pblock is HARD (strict containment)"
}

# ---- report ----------------------------------------------------------------
puts "INFO \[evict_non_critical\] Created pblock '$evict_pb_name':"
puts "  Region: $evict_region"
puts "  Cells:  $total"
puts "  Soft:   $evict_soft"
puts "INFO \[evict_non_critical\] Non-critical logic pushed to die edges."
puts "  Central routing resources are now available for 200 MHz datapath."
