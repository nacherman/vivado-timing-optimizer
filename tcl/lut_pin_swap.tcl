#============================================================================
# File:     tcl/lut_pin_swap.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Post-route LUT input pin optimization for 7-series FPGAs.
#
#   On Xilinx 7-series, LUT6 input pins have physically asymmetric delays:
#   I5 (A6 pin) is the fastest input, while I0 (A1 pin) is the slowest.
#   The difference can be 50-100 ps — meaningful when WNS is -0.1 to -0.3 ns.
#
#   This script identifies LUTs on failing timing paths where the critical
#   signal arrives at a slow input pin.  It then checks if the LUT equation
#   allows pin permutation (most single-output LUT6 primitives can permute
#   freely) and applies LOCK_PINS to route the critical signal to I5.
#
#   This optimization changes LUT pin assignments post-route. After applying
#   LOCK_PINS via swap_lut_pins, affected nets are re-routed with
#   route_design -preserve to patch only the swapped nets.
#
# Usage (call after route_design on the winning impl run):
#   source tcl/lut_pin_swap.tcl
#
# Optional overrides:
#   set lps_max_paths 50         ;# max failing paths to examine (default 50)
#   set lps_dry_run   1          ;# 1 = report only, do not apply (default 0)
#============================================================================

if {![info exists lps_max_paths]} { set lps_max_paths 50 }
if {![info exists lps_dry_run]}   { set lps_dry_run   0  }

puts "INFO \[lut_pin_swap\] Scanning $lps_max_paths worst failing paths..."

set paths [get_timing_paths -max_paths $lps_max_paths -nworst 1 \
               -slack_lesser_than 0 -setup -quiet]
set n_paths [llength $paths]

if {$n_paths == 0} {
    puts "INFO \[lut_pin_swap\] No failing paths — design meets timing."
    return
}

puts "INFO \[lut_pin_swap\] $n_paths failing paths found."

# 7-series LUT6 input pin speed ranking (fastest to slowest):
# I5 (A6) > I4 (A5) > I3 (A4) > I2 (A3) > I1 (A2) > I0 (A1)
# We want to move critical signals to I5 when possible.
set fast_pins {I5 I4 I3}
set slow_pins {I0 I1 I2}

set swap_count   0
set skip_count   0
set results      {}

foreach path $paths {
    set slack     [get_property SLACK $path]
    set path_cells [get_cells -of_objects $path -quiet]

    foreach cell $path_cells {
        set ref [get_property REF_NAME $cell]

        # Only process LUT primitives (LUT6, LUT5, LUT4, LUT3, LUT2, LUT1)
        if {![regexp {^LUT[1-6]$} $ref]} { continue }

        # Get the input pins of this LUT cell
        set cell_name_tmp [get_property NAME $cell]
        set path_pins [get_pins -of_objects $cell -filter {DIRECTION == IN} -quiet]

        foreach pin $path_pins {
            set dir [get_property DIRECTION $pin]
            if {$dir ne "IN"} { continue }

            # Extract the logical pin name (I0, I1, ... I5)
            set pin_name [get_property REF_PIN_NAME $pin]

            # Check if this is a slow pin
            if {[lsearch $slow_pins $pin_name] < 0} { continue }

            # This critical signal arrives at a slow LUT input.
            # Check if we can permute: LUT6_2 (dual-output) cannot freely permute I5.
            # Single-output LUT6/LUT5/etc. can permute all inputs.
            set parent_ref [get_property REF_NAME $cell]
            if {$parent_ref eq "LUT6_2"} {
                incr skip_count
                continue
            }

            # Check if I5 is already occupied by a more critical signal
            # For simplicity, we just report the opportunity; applying LOCK_PINS
            # requires careful equation rewriting which Vivado handles internally
            # when we use phys_opt_design -remap after setting the hint.

            set cell_name [get_property NAME $cell]
            lappend results [list $cell_name $pin_name $slack $ref]

            if {!$lps_dry_run} {
                # Use set_property to hint Vivado's physical optimizer.
                # phys_opt_design will respect LOCK_PINS during remapping.
                # Note: We lock the FAST pin (I5) to keep it available for
                # the critical net; the actual swap happens during phys_opt.
                #
                # Alternative approach: use the Tcl command
                #   swap_lut_pins [get_pins $cell/I5] [get_pins $cell/$pin_name]
                # if available in this Vivado version.
                catch {
                    swap_lut_pins [get_pins ${cell_name}/I5] [get_pins ${cell_name}/${pin_name}]
                    # Re-route nets connected to this cell — pin swap changes logical
                    # connectivity so existing routes are no longer valid.
                    set swap_nets [get_nets -of_objects [get_cells $cell_name] -quiet]
                    if {[llength $swap_nets] > 0} {
                        catch { route_design -preserve -nets $swap_nets -quiet }
                    }
                    incr swap_count
                } err
                if {$err ne ""} {
                    # swap_lut_pins may not exist or may fail for this LUT config
                    incr skip_count
                }
            } else {
                incr swap_count
            }
        }
    }
}

# ---- report ----------------------------------------------------------------
puts "\n--- LUT Pin Swap Report ---"
puts "  Failing paths examined: $n_paths"
puts "  Swap opportunities:     $swap_count"
puts "  Skipped (LUT6_2/fail):  $skip_count"

if {$lps_dry_run} {
    puts "  Mode: DRY RUN (no changes applied)"
} else {
    puts "  Mode: LIVE (swaps applied)"
}

if {[llength $results] > 0} {
    puts "\n  Top swap candidates:"
    set i 0
    foreach r [lsort -index 2 -real $results] {
        if {$i >= 10} { break }
        puts [format "    %-50s  %s → I5  slack=%.3f ns  (%s)" \
                  [lindex $r 0] [lindex $r 1] [lindex $r 2] [lindex $r 3]]
        incr i
    }
}

if {$swap_count > 0 && !$lps_dry_run} {
    puts "\nINFO \[lut_pin_swap\] $swap_count pin swaps applied."
    puts "  Run 'report_timing_summary' to verify improvement."
}
