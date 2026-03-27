#============================================================================
# File:     tcl/critical_path_surgery.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Post-route surgical cell movement for precision timing closure.
#   Operates on failing paths after route_design, moving intermediate
#   LUTs closer to the source-destination axis to reduce routing delay.
#
#   Algorithm:
#   1. Get worst failing setup paths (WNS < 0)
#   2. For each path, identify intermediate cells (not source/dest FFs)
#   3. Skip immovable cells: CARRY4 chains, LOC-fixed, DSP48, BRAM
#   4. For each movable intermediate cell:
#      a. Calculate bounding box between path source and destination
#      b. Find empty SLICEs near the source-dest diagonal
#      c. Score candidate sites using the Manhattan timing model
#      d. Unplace cell, place at best candidate, re-route affected nets
#   5. Re-check timing; rollback if WNS degrades
#
#   Uses timing_model_lut.tcl for fast delay scoring without re-routing.
#   Each cell move is scored by comparing predicted total path delay at
#   current position vs candidate position.
#
# Safety constraints:
#   - Never moves CARRY4 chains or their associated LUTs
#   - Never moves LOC-fixed cells (I/O buffers, specific IP)
#   - Never moves DSP48E1 or BRAM (limited legal sites)
#   - Maximum N cell moves per invocation (configurable)
#   - Rollback if total WNS gets worse
#
# Usage (call after route_design, with timing_model_lut.tcl sourced):
#   source tcl/timing_model_lut.tcl
#   source tcl/critical_path_surgery.tcl
#
# Optional overrides:
#   set cps_max_paths    50      ;# max failing paths to examine
#   set cps_max_moves    20      ;# max cell moves per run
#   set cps_search_radius 10     ;# SLICE search radius around target
#   set cps_dry_run      1       ;# 1 = report only, 0 = apply moves
#   set cps_min_improve  0.050   ;# min predicted delay improvement (ns) to move
#============================================================================

if {![info exists cps_max_paths]}    { set cps_max_paths    50 }
if {![info exists cps_max_moves]}    { set cps_max_moves    20 }
if {![info exists cps_search_radius]} { set cps_search_radius 10 }
if {![info exists cps_dry_run]}      { set cps_dry_run      0 }
if {![info exists cps_min_improve]}  { set cps_min_improve  0.050 }

# Verify timing model is loaded
if {[info procs tme_predict_delay] eq ""} {
    puts "ERROR \[critical_path_surgery\] Timing model not loaded."
    puts "  Run: source tcl/timing_model_lut.tcl"
    puts "  Then re-run this script."
    return
}

puts "INFO \[critical_path_surgery\] Starting surgical optimization..."
puts "  Max paths: $cps_max_paths"
puts "  Max moves: $cps_max_moves"
puts "  Search radius: $cps_search_radius SLICEs"
puts "  Min improvement: $cps_min_improve ns"
puts "  Mode: [expr {$cps_dry_run ? "DRY RUN" : "LIVE"}]"

# ---- record initial WNS for rollback check ---------------------------------
set wns_paths_init [get_timing_paths -max_paths 1 -nworst 1 -setup -quiet]
if {[llength $wns_paths_init] > 0} {
    set initial_wns [expr {double([get_property SLACK [lindex $wns_paths_init 0]])}]
} else {
    set initial_wns 0.0
}
puts "  Initial WNS: $initial_wns ns"
set prev_wns $initial_wns   ;# tracks WNS after each individual move

# Save pre-surgery checkpoint for rollback
set cps_presurgery_dcp "/tmp/vtopt_presurgery.dcp"
catch { write_checkpoint -force $cps_presurgery_dcp -quiet }
puts "  Pre-surgery checkpoint: $cps_presurgery_dcp"

# ---- helper: get SLICE coordinates -----------------------------------------
proc cps_get_coords {cell} {
    set site [get_property SITE $cell -quiet]
    if {$site eq "" || $site eq "{}"} {
        return [list -1 -1]
    }
    if {[regexp {_X(\d+)Y(\d+)} $site -> x y]} {
        return [list $x $y]
    }
    return [list -1 -1]
}

# ---- helper: determine clock region from coordinates -----------------------
# XC7Z010 constants: HROW at Y=50, X goes to 43 (midpoint ~22), 100 rows
# Override for other devices by setting cps_hrow_x / cps_hrow_y before sourcing
if {![info exists cps_hrow_x]} { set cps_hrow_x 22 }
if {![info exists cps_hrow_y]} { set cps_hrow_y 50 }
if {![info exists cps_max_x]}  { set cps_max_x  43 }
if {![info exists cps_max_y]}  { set cps_max_y  99 }

proc cps_get_region {x y} {
    upvar #0 cps_hrow_x hx cps_hrow_y hy
    if {$x < 0 || $y < 0} { return "unknown" }
    set rx [expr {$x >= $hx ? 1 : 0}]
    set ry [expr {$y >= $hy ? 1 : 0}]
    return "X${rx}Y${ry}"
}

# ---- helper: check if cell is immovable ------------------------------------
proc cps_is_immovable {cell} {
    set ref [get_property REF_NAME $cell -quiet]

    # CARRY chains are rigid — never move
    if {[regexp {CARRY} $ref]} { return 1 }

    # DSP and BRAM have limited legal sites — too risky to move
    if {[regexp {DSP} $ref]}  { return 1 }
    if {[regexp {RAM} $ref]}  { return 1 }
    if {[regexp {FIFO} $ref]} { return 1 }

    # I/O buffers are LOC-fixed
    if {[regexp {^[IO]BUF} $ref]} { return 1 }
    if {[regexp {^BUF} $ref]}     { return 1 }

    # Check for LOC constraint (user-fixed placement)
    set loc [get_property LOC $cell -quiet]
    set is_fixed [get_property IS_LOC_FIXED $cell -quiet]
    if {$is_fixed eq "1" || $is_fixed eq "TRUE"} { return 1 }

    return 0
}

# ---- helper: check if a cell is adjacent to a CARRY chain ------------------
# Returns 1 if this cell drives CARRY4 DI/S pins (fan-in LUT)
# OR if this cell is driven by CARRY4 O/CO outputs (fan-out from chain).
# Both cases mean moving the cell would lengthen the carry-path routing.
proc cps_feeds_carry {cell} {
    # Check outputs: does this cell drive any CARRY4 input?
    set out_pins [get_pins -of_objects $cell -filter {DIRECTION == OUT} -quiet]
    foreach pin $out_pins {
        set nets [get_nets -of_objects $pin -quiet]
        foreach net $nets {
            set sink_pins [get_pins -of_objects $net -filter {DIRECTION == IN} -quiet]
            foreach sp $sink_pins {
                set sink_cell [get_cells -of_objects $sp -quiet]
                if {[llength $sink_cell] > 0} {
                    set sink_ref [get_property REF_NAME $sink_cell]
                    if {[regexp {CARRY} $sink_ref]} { return 1 }
                }
            }
        }
    }
    # Check inputs: is this cell driven by any CARRY4 output (O or CO pins)?
    set in_pins [get_pins -of_objects $cell -filter {DIRECTION == IN} -quiet]
    foreach pin $in_pins {
        set nets [get_nets -of_objects $pin -quiet]
        foreach net $nets {
            set src_pins [get_pins -of_objects $net -filter {DIRECTION == OUT} -quiet]
            foreach sp $src_pins {
                set src_cell [get_cells -of_objects $sp -quiet]
                if {[llength $src_cell] > 0} {
                    set src_ref [get_property REF_NAME $src_cell]
                    if {[regexp {CARRY} $src_ref]} { return 1 }
                }
            }
        }
    }
    return 0
}

# ---- helper: find empty SLICE sites near a target coordinate ---------------
proc cps_find_candidate_sites {target_x target_y radius} {
    upvar #0 cps_max_x mx cps_max_y my
    set candidates {}
    set x_min [expr {max(0, $target_x - $radius)}]
    set x_max [expr {min($mx, $target_x + $radius)}]
    set y_min [expr {max(0, $target_y - $radius)}]
    set y_max [expr {min($my, $target_y + $radius)}]

    for {set x $x_min} {$x <= $x_max} {incr x} {
        for {set y $y_min} {$y <= $y_max} {incr y} {
            # Check for both SLICEL and SLICEM
            foreach prefix {SLICE_X} {
                set site_name "${prefix}${x}Y${y}"
                set site [get_sites $site_name -quiet]
                if {[llength $site] == 0} { continue }

                # Check if site has capacity (not fully occupied)
                set used [get_property IS_USED $site -quiet]
                if {$used ne "1" && $used ne "TRUE"} {
                    lappend candidates [list $x $y $site_name]
                }
            }
        }
    }
    return $candidates
}

# ---- helper: compute target position on the source-dest diagonal -----------
# Returns the ideal point on the line segment from src to dst
# at fraction t (0=src, 1=dst) closest to reducing delay
proc cps_ideal_position {src_x src_y dst_x dst_y cell_x cell_y} {
    # Project cell position onto src→dst line segment
    set dx [expr {double($dst_x - $src_x)}]
    set dy [expr {double($dst_y - $src_y)}]
    set len_sq [expr {$dx*$dx + $dy*$dy}]

    if {$len_sq < 1.0} {
        # Source and destination are essentially at the same point
        return [list $src_x $src_y]
    }

    # Parameter t of projection onto the line segment
    set t [expr {(($cell_x - $src_x)*$dx + ($cell_y - $src_y)*$dy) / $len_sq}]
    set t [expr {max(0.0, min(1.0, $t))}]

    set ideal_x [expr {int($src_x + $t * $dx)}]
    set ideal_y [expr {int($src_y + $t * $dy)}]

    return [list $ideal_x $ideal_y]
}

# ---- main surgery loop ----------------------------------------------------
set paths [get_timing_paths -max_paths $cps_max_paths -nworst 1 \
               -slack_lesser_than 0 -setup -quiet]
set n_paths [llength $paths]

if {$n_paths == 0} {
    puts "INFO \[critical_path_surgery\] No failing paths — design meets timing."
    return
}

puts "\nINFO \[critical_path_surgery\] $n_paths failing paths found."

set move_count     0
set skip_count     0
set improve_total  0.0
set moved_cells    {}
set move_log       {}

foreach path $paths {
    if {$move_count >= $cps_max_moves} {
        puts "  Reached max moves ($cps_max_moves), stopping."
        break
    }

    set slack [get_property SLACK $path]
    set path_cells [get_cells -of_objects $path -quiet]
    set n_cells [llength $path_cells]

    if {$n_cells < 3} { continue }  ;# Need at least src, intermediate, dst

    # Source and destination are first and last cells on the path
    set src_cell [lindex $path_cells 0]
    set dst_cell [lindex $path_cells end]
    lassign [cps_get_coords $src_cell] src_x src_y
    lassign [cps_get_coords $dst_cell] dst_x dst_y

    if {$src_x < 0 || $dst_x < 0} { continue }  ;# Unplaced endpoints

    # Examine intermediate cells (skip first and last)
    for {set i 1} {$i < $n_cells - 1} {incr i} {
        if {$move_count >= $cps_max_moves} { break }

        set cell [lindex $path_cells $i]
        set cell_name [get_property NAME $cell]

        # Skip if already moved this cell
        if {[lsearch $moved_cells $cell_name] >= 0} { continue }

        # Skip immovable cells
        if {[cps_is_immovable $cell]} {
            incr skip_count
            continue
        }

        # Skip cells feeding CARRY chains (would break chain)
        if {[cps_feeds_carry $cell]} {
            incr skip_count
            continue
        }

        lassign [cps_get_coords $cell] cell_x cell_y
        if {$cell_x < 0} { continue }

        set cell_ref [get_property REF_NAME $cell]
        set cell_region [cps_get_region $cell_x $cell_y]

        # Calculate ideal position (projection onto src→dst line)
        lassign [cps_ideal_position $src_x $src_y $dst_x $dst_y $cell_x $cell_y] ideal_x ideal_y

        # How far is the cell from its ideal position?
        set dist_from_ideal [expr {abs($cell_x - $ideal_x) + abs($cell_y - $ideal_y)}]
        if {$dist_from_ideal < 3} {
            # Cell is already well-placed — skip
            continue
        }

        # Get nets connected to this cell (for delay scoring)
        set cell_nets [get_nets -of_objects $cell -quiet]
        set fanout 1
        foreach net $cell_nets {
            set fo [llength [get_pins -of_objects $net -filter {DIRECTION == IN} -quiet]]
            if {$fo > $fanout} { set fanout $fo }
        }

        set is_carry 0  ;# Already filtered out CARRY cells

        # Score current position
        set dx_to_src [expr {abs($cell_x - $src_x)}]
        set dy_to_src [expr {abs($cell_y - $src_y)}]
        set dx_to_dst [expr {abs($cell_x - $dst_x)}]
        set dy_to_dst [expr {abs($cell_y - $dst_y)}]
        set crosses_src [expr {[cps_get_region $cell_x $cell_y] ne [cps_get_region $src_x $src_y]}]
        set crosses_dst [expr {[cps_get_region $cell_x $cell_y] ne [cps_get_region $dst_x $dst_y]}]

        set current_delay [expr {
            [tme_predict_delay $dx_to_src $dy_to_src $fanout $crosses_src $is_carry] +
            [tme_predict_delay $dx_to_dst $dy_to_dst $fanout $crosses_dst $is_carry]
        }]

        # Find best candidate site near ideal position
        set candidates [cps_find_candidate_sites $ideal_x $ideal_y $cps_search_radius]
        if {[llength $candidates] == 0} { continue }

        set best_site ""
        set best_delay 999.0
        set best_x -1
        set best_y -1

        foreach candidate $candidates {
            lassign $candidate cand_x cand_y cand_site

            set dx_cs [expr {abs($cand_x - $src_x)}]
            set dy_cs [expr {abs($cand_y - $src_y)}]
            set dx_cd [expr {abs($cand_x - $dst_x)}]
            set dy_cd [expr {abs($cand_y - $dst_y)}]
            set cr_src [expr {[cps_get_region $cand_x $cand_y] ne [cps_get_region $src_x $src_y]}]
            set cr_dst [expr {[cps_get_region $cand_x $cand_y] ne [cps_get_region $dst_x $dst_y]}]

            set cand_delay [expr {
                [tme_predict_delay $dx_cs $dy_cs $fanout $cr_src $is_carry] +
                [tme_predict_delay $dx_cd $dy_cd $fanout $cr_dst $is_carry]
            }]

            if {$cand_delay < $best_delay} {
                set best_delay $cand_delay
                set best_site  $cand_site
                set best_x     $cand_x
                set best_y     $cand_y
            }
        }

        if {$best_site eq ""} { continue }

        set improvement [expr {$current_delay - $best_delay}]

        if {$improvement < $cps_min_improve} {
            # Not enough improvement to justify the move
            continue
        }

        lappend move_log [list $cell_name $cell_ref \
            "($cell_x,$cell_y)→($best_x,$best_y)" \
            [format "%.3f" $improvement] [format "%.3f" $slack]]

        if {!$cps_dry_run} {
            # Perform the move
            set path_nets [get_nets -of_objects $cell -quiet]

            # Guard: skip if no nets found (route_design -nets {} reroutes everything)
            if {[llength $path_nets] == 0} {
                puts "  WARNING: No nets found for $cell_name — skipping"
                incr skip_count
                continue
            }

            # Unroute affected nets
            catch { route_design -unroute -nets $path_nets -quiet }

            # Unplace and re-place
            catch {
                unplace_cell $cell
                place_cell $cell $best_site
            } move_err

            if {$move_err ne ""} {
                puts "  WARNING: Failed to move $cell_name: $move_err"
                incr skip_count
                continue
            }

            # Re-route affected nets (-preserve avoids disrupting non-path routes)
            catch { route_design -preserve -nets $path_nets -quiet }

            # Per-move WNS check: roll back immediately if this move degraded timing
            set wns_paths_now [get_timing_paths -max_paths 1 -nworst 1 -setup -quiet]
            set wns_now $prev_wns
            if {[llength $wns_paths_now] > 0} {
                set wns_now [expr {double([get_property SLACK [lindex $wns_paths_now 0]])}]
            }
            if {$wns_now < $prev_wns} {
                puts "  INFO: Move of $cell_name worsened WNS ($prev_wns → $wns_now ns) — rolling back"
                set orig_site "SLICE_X${cell_x}Y${cell_y}"
                catch { route_design -unroute -nets $path_nets -quiet }
                catch { unplace_cell $cell }
                catch { place_cell $cell $orig_site }
                catch { route_design -preserve -nets $path_nets -quiet }
                incr skip_count
            } else {
                lappend moved_cells $cell_name
                incr move_count
                set improve_total [expr {$improve_total + $improvement}]
                set prev_wns $wns_now
            }
        } else {
            incr move_count
            set improve_total [expr {$improve_total + $improvement}]
        }
    }
}

# ---- final WNS check -------------------------------------------------------
# Note: individual bad moves are already rolled back per-move via prev_wns.
# The global checkpoint restore is intentionally NOT used here — it would
# erase all successfully-committed moves to undo one bad one.
# If final WNS < initial, per-move rollback should have prevented it;
# this block only reports the outcome.
if {!$cps_dry_run && $move_count > 0} {
    set wns_paths_final [get_timing_paths -max_paths 1 -nworst 1 -setup -quiet]
    if {[llength $wns_paths_final] > 0} {
        set final_wns [expr {double([get_property SLACK [lindex $wns_paths_final 0]])}]
    } else {
        set final_wns 0.0
    }
    set wns_delta [expr {$final_wns - $initial_wns}]

    if {$final_wns < $initial_wns} {
        puts "\nWARNING \[critical_path_surgery\] Final WNS ($final_wns ns) < initial ($initial_wns ns)."
        puts "  Per-move rollback should have prevented this. Check for accumulated drift."
        puts "  Checkpoint available for manual rollback: $cps_presurgery_dcp"
    } else {
        puts "\nINFO \[critical_path_surgery\] WNS improved: $initial_wns → $final_wns ns (delta: +$wns_delta)"
    }
}

# ---- report ----------------------------------------------------------------
puts "\n--- Critical Path Surgery Report ---"
puts "  Failing paths examined: $n_paths"
puts "  Cell moves applied:    $move_count"
puts "  Cells skipped:         $skip_count"
puts "  Predicted improvement: [format "%.3f" $improve_total] ns (total)"

if {$cps_dry_run} {
    puts "  Mode: DRY RUN (no changes applied)"
} else {
    puts "  Mode: LIVE (moves applied)"
}

if {[llength $move_log] > 0} {
    puts "\n  Move details:"
    puts [format "    %-45s %-8s %-20s %8s %8s" "Cell" "Type" "Move" "Impr(ns)" "Slack"]
    puts "    [string repeat - 95]"
    foreach entry $move_log {
        lassign $entry name ref move impr slk
        puts [format "    %-45s %-8s %-20s %8s %8s" $name $ref $move $impr $slk]
    }
}

if {$move_count > 0 && !$cps_dry_run} {
    puts "\nINFO \[critical_path_surgery\] $move_count surgical moves complete."
    puts "  Run 'report_timing_summary' to verify final WNS."
}
