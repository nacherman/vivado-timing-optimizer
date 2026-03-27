#============================================================================
# File:     tcl/pblock_auto.tcl
# Author:   Nils_Achermann
# Version:  1.2
# Date:     2026-03-26
#
# Description:
#   Automatic per-instance pblock assignment.  Discovers the device's clock
#   regions at runtime and assigns each listed hierarchy instance to its own
#   region.  Keeps BRAMs and DSPs co-located with associated logic,
#   eliminating cross-region routing on address/data paths.
#
#   Optional I/O-aware anchoring: if $io_anchor_map is set, instances are
#   assigned to clock regions adjacent to their I/O banks rather than using
#   the default interleaved order.  This prevents routing across the full die
#   for paths that drive or receive from specific I/O banks.
#
# Usage:
#   # Basic — auto-distribute across clock regions:
#   set pblock_instances {inst_a inst_b inst_c inst_d}
#   source tcl/pblock_auto.tcl
#
#   # I/O-aware — anchor each instance to a specific region:
#   set pblock_instances {i_ch0 i_ch1 i_ch2 i_ch3}
#   set io_anchor_map    {i_ch0 X0Y0  i_ch1 X0Y0  i_ch2 X0Y1  i_ch3 X0Y1}
#   source tcl/pblock_auto.tcl
#
# Requires:  Vivado 2018.3 or later (project or non-project mode).
#============================================================================

# ---- instance list --------------------------------------------------------
if {![info exists pblock_instances]} {
    puts "WARNING \[pblock_auto\] \$pblock_instances not set. Using empty list."
    set pblock_instances {}
}

set n_inst [llength $pblock_instances]
if {$n_inst == 0} {
    puts "WARNING \[pblock_auto\] No instances to assign — exiting."
    return
}

# ---- query device clock regions -------------------------------------------
set all_regions [lsort [get_clock_regions]]
set n_regions   [llength $all_regions]
puts "INFO \[pblock_auto\] Device has $n_regions clock regions: $all_regions"

if {$n_regions < $n_inst} {
    puts "WARNING \[pblock_auto\] Fewer clock regions ($n_regions) than instances\
          ($n_inst). Some instances will share a region."
}

# ---- sort regions into column-interleaved order (default assignment) ------
# Collect X0 and X1 column regions separately, sort by Y.
set x_cols {}
foreach r $all_regions {
    regexp {X(\d+)Y(\d+)} $r -> x y
    if {![dict exists $x_cols $x]} { dict set x_cols $x {} }
    dict lappend x_cols $x $r
}
# Interleave: X0Y0, X1Y0, X0Y1, X1Y1, ...
set sorted_cols {}
foreach x [lsort -integer [dict keys $x_cols]] {
    lappend sorted_cols [lsort [dict get $x_cols $x]]
}
set interleaved {}
set max_y [llength [lindex $sorted_cols 0]]
for {set y 0} {$y < $max_y} {incr y} {
    foreach col $sorted_cols {
        if {$y < [llength $col]} { lappend interleaved [lindex $col $y] }
    }
}

# ---- delete any existing pblocks for these instances ----------------------
foreach inst $pblock_instances {
    set pb "pb_${inst}"
    if {[llength [get_pblocks $pb -quiet]] > 0} {
        delete_pblock [get_pblocks $pb]
        puts "INFO \[pblock_auto\] Deleted existing pblock $pb"
    }
}

# ---- create and assign pblocks --------------------------------------------
set assigned 0
for {set i 0} {$i < $n_inst} {incr i} {
    set inst [lindex $pblock_instances $i]
    set pb   "pb_${inst}"

    # Determine region: use io_anchor_map, then BRAM-location query, then fallback
    if {[info exists io_anchor_map] && [dict exists $io_anchor_map $inst]} {
        set region [dict get $io_anchor_map $inst]
        puts "INFO \[pblock_auto\] I/O-aware: $inst anchored to $region"
    } else {
        # Query BRAMs inside this hierarchy — their clock region is the natural home.
        # get_property CLOCK_REGION returns "X#Y#" directly (no CLOCKREGION_ prefix).
        set brams [get_cells -hierarchical \
            -filter "NAME =~ *${inst}* && \
                     (REF_NAME =~ RAMB36E1 || REF_NAME =~ RAMB18E1)" -quiet]
        if {[llength $brams] > 0} {
            set bram_region [get_property CLOCK_REGION [lindex $brams 0] -quiet]
            if {$bram_region ne "" && $bram_region ne "0"} {
                set region $bram_region
                puts "INFO \[pblock_auto\] BRAM-aware: $inst BRAMs in CLOCKREGION_${region}"
            } else {
                set region [lindex $interleaved [expr {$i % $n_regions}]]
                puts "INFO \[pblock_auto\] No BRAM region found for $inst — using interleaved: $region"
            }
        } else {
            set region [lindex $interleaved [expr {$i % $n_regions}]]
        }
    }

    # Match hierarchy cells (FSM, evaluator, BRAM, DSP all included)
    set cells [get_cells -hierarchical -filter "NAME =~ *${inst}*" -quiet]
    if {[llength $cells] == 0} {
        puts "WARNING \[pblock_auto\] No cells found for $inst — skipping"
        continue
    }

    create_pblock $pb
    add_cells_to_pblock [get_pblocks $pb] $cells
    resize_pblock        [get_pblocks $pb] -add "CLOCKREGION_${region}"
    set_property IS_SOFT TRUE              [get_pblocks $pb]

    puts "INFO \[pblock_auto\] $pb : [llength $cells] cells → CLOCKREGION_${region}"
    incr assigned
}

# ---- summary --------------------------------------------------------------
puts "INFO \[pblock_auto\] Done. $assigned pblocks created."
puts "INFO \[pblock_auto\] Tip: set \$io_anchor_map to lock instances near their I/O banks."
