#============================================================================
# File:     tcl/multi_directive_impl.tcl
# Author:   Nils_Achermann
# Version:  1.3
# Date:     2026-03-26
#
# Description:
#   General-purpose multi-directive implementation runner.
#   Launches 4 parallel impl runs, each with a distinct place_design directive
#   paired with a complementary phys_opt directive.
#
#   Each run uses a different combination to maximise the chance of escaping
#   local placement minima:
#     Run 0: Explore            + AggressiveExplore      (broad search)
#     Run 1: ExtraTimingOpt     + Explore                (timing focus + standard phys-opt)
#     Run 2: AltSpreadLogic_high + AggressiveExplore     (spread + broad phys-opt)
#     Run 3: AltSpreadLogic_low  + Explore               (light spread + standard phys-opt)
#
#   Uses Tcl API for WNS/TNS — no text-report parsing.
#   Resolves top-module name dynamically for correct bitstream path.
#
# Usage:
#   vivado -mode batch \
#     -source tcl/multi_directive_impl.tcl \
#     -tclargs <project.xpr> [<phase_tag>]
#
# Environment variables:
#   VTOPT_JOBS  Jobs per run (default: floor(nproc/4), min 2)
#
# Output:
#   - Best bitstream copied to impl_1/<top_module>.bit
#   - /tmp/mdi_<phase_tag>_results.csv
#   - /tmp/mdi_<phase_tag>_timing.rpt  (winner)
#   - /tmp/mdi_<phase_tag>_util.rpt    (winner)
#============================================================================

set xpr_path  [lindex $argv 0]
set phase_tag [expr {[llength $argv] > 1 ? [lindex $argv 1] : "run"}]

# Cap jobs per run to avoid CPU thrashing across 4 parallel runs
if {[info exists env(VTOPT_JOBS)]} {
    set n_jobs $env(VTOPT_JOBS)
} else {
    set ncpu   [exec nproc]
    set n_jobs [expr {max(2, int($ncpu / 4))}]
}

# ---- directive pairings (opt_design + place + phys_opt) ------------------
set place_directives   {Explore ExtraTimingOpt AltSpreadLogic_high AltSpreadLogic_low}
set physopt_directives {AggressiveExplore Explore AggressiveExplore Explore}
set optdes_directives  {ExploreArea ExploreWithRemap ExploreArea ExploreWithRemap}
set n_runs [llength $place_directives]

puts "======================================================================"
puts " Multi-Directive Impl Runner  v1.3 | phase=$phase_tag | runs=$n_runs"
puts " Jobs/run: $n_jobs"
puts "======================================================================"

open_project $xpr_path

# ---- verify synthesis complete -------------------------------------------
set synth_prog [get_property PROGRESS [get_runs synth_1]]
if {$synth_prog ne "100%"} {
    puts "ERROR \[mdi\] synth_1 not complete ($synth_prog). Run synthesis first."
    close_project
    exit 1
}
puts "INFO \[mdi\] synth_1 at 100% — proceeding to implementation."

# ---- apply pblocks if instances configured --------------------------------
if {[info exists pblock_instances] && [llength $pblock_instances] > 0} {
    puts "INFO \[mdi\] Applying pblocks for: $pblock_instances"
    open_run synth_1 -name synth_netlist
    source [file dirname [info script]]/pblock_auto.tcl
    close_design
}

# ---- create and configure impl runs --------------------------------------
puts "INFO \[mdi\] Creating $n_runs impl runs..."
set run_names {}
for {set s 0} {$s < $n_runs} {incr s} {
    set rname     "impl_mdi_${s}"
    set place_d   [lindex $place_directives   $s]
    set physopt_d [lindex $physopt_directives $s]
    set optdes_d  [lindex $optdes_directives  $s]

    if {[llength [get_runs $rname -quiet]] > 0} {
        reset_run $rname
    } else {
        create_run $rname -parent_run synth_1 \
            -flow {Vivado Implementation 2024}
    }

    set_property strategy \
        Performance_ExplorePostRoutePhysOpt [get_runs $rname]
    set_property STEPS.OPT_DESIGN.ARGS.DIRECTIVE      $optdes_d  [get_runs $rname]
    set_property STEPS.PLACE_DESIGN.ARGS.DIRECTIVE    $place_d   [get_runs $rname]
    set_property STEPS.PHYS_OPT_DESIGN.ARGS.DIRECTIVE $physopt_d [get_runs $rname]
    set_property STEPS.ROUTE_DESIGN.ARGS.DIRECTIVE    AggressiveExplore [get_runs $rname]
    set_property STEPS.POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED true [get_runs $rname]
    set_property STEPS.POST_ROUTE_PHYS_OPT_DESIGN.ARGS.DIRECTIVE \
        $physopt_d [get_runs $rname]

    # Clock over-constraining hooks (UG949 §I.5)
    set tool_dir [file normalize [file dirname [info script]]]
    set_property STEPS.PLACE_DESIGN.TCL.PRE  ${tool_dir}/overconstrain.tcl    [get_runs $rname]
    set_property STEPS.ROUTE_DESIGN.TCL.PRE  ${tool_dir}/relax_constraint.tcl [get_runs $rname]

    # Incremental checkpoint reuse
    set golden_ckpt "checkpoints/impl_golden.dcp"
    if {[file exists $golden_ckpt]} {
        set_property INCREMENTAL_CHECKPOINT $golden_ckpt [get_runs $rname]
        puts "  $rname: incremental checkpoint applied"
    }

    lappend run_names $rname
    puts "  $rname: opt=$optdes_d  place=$place_d  physopt=$physopt_d"
}

# ---- launch all in parallel ----------------------------------------------
puts "INFO \[mdi\] Launching $n_runs runs in parallel ($n_jobs jobs each)..."
foreach rn $run_names {
    launch_runs $rn -to_step write_bitstream -jobs $n_jobs
}
foreach rn $run_names {
    wait_on_run $rn
    puts "  $rn: [get_property PROGRESS [get_runs $rn]]"
}

# ---- collect WNS via Tcl API (no text parsing) ---------------------------
puts "INFO \[mdi\] Collecting WNS..."
set best_run ""
set best_wns -9999.0
set results  {}

foreach rn $run_names {
    if {[get_property PROGRESS [get_runs $rn]] ne "100%"} {
        puts "  WARNING: $rn incomplete — skipping"
        continue
    }
    open_run $rn
    set worst [get_timing_paths -max_paths 1 -slack_lesser_than 0 -quiet]
    if {[llength $worst] > 0} {
        set wns [expr {double([get_property SLACK $worst])}]
    } else {
        set best [get_timing_paths -max_paths 1 -quiet]
        set wns  [expr {[llength $best] > 0 ? double([get_property SLACK $best]) : 0.0}]
    }
    report_timing_summary -file "/tmp/mdi_${phase_tag}_${rn}_timing.rpt" \
        -warn_on_violation -quiet
    close_design
    lappend results [list $rn $wns]
    puts "  $rn  WNS=$wns ns"
    if {$wns > $best_wns} { set best_wns $wns; set best_run $rn }
}

# ---- promote winner (resolve top-module name dynamically) ----------------
puts "INFO \[mdi\] Winner: $best_run  WNS=$best_wns ns"
set proj_dir  [file dirname $xpr_path]
set proj_name [file rootname [file tail $xpr_path]]
open_run $best_run
set top_module [get_property TOP [current_fileset]]
set bit_src "${proj_dir}/${proj_name}.runs/${best_run}/${top_module}.bit"
set bit_dst "${proj_dir}/${proj_name}.runs/impl_1/${top_module}.bit"
if {[file exists $bit_src]} {
    file copy -force $bit_src $bit_dst
    puts "INFO \[mdi\] Bitstream promoted: impl_1/${top_module}.bit"
} else {
    puts "WARNING \[mdi\] Bitstream not found at $bit_src"
}
report_timing_summary -file "/tmp/mdi_${phase_tag}_timing.rpt" -warn_on_violation
report_utilization    -file "/tmp/mdi_${phase_tag}_util.rpt"
close_design

# ---- results CSV ---------------------------------------------------------
set csv [open "/tmp/mdi_${phase_tag}_results.csv" w]
puts $csv "run,opt_directive,place_directive,physopt_directive,wns_ns,winner"
for {set s 0} {$s < [llength $results]} {incr s} {
    set r  [lindex $results $s]
    set od [lindex $optdes_directives  $s]
    set pd [lindex $place_directives   $s]
    set pp [lindex $physopt_directives $s]
    puts $csv "[lindex $r 0],$od,$pd,$pp,[lindex $r 1],[expr {[lindex $r 0] eq $best_run ? 1 : 0}]"
}
close $csv

# ---- final summary -------------------------------------------------------
puts "\n======================================================================"
puts " Results for phase=$phase_tag"
puts "======================================================================"
foreach r $results {
    set mark [expr {[lindex $r 0] eq $best_run ? " <-- WINNER" : ""}]
    puts "  [format %-25s [lindex $r 0]]  WNS=[lindex $r 1] ns$mark"
}
if {$best_wns >= 0} {
    puts "\n  STATUS: TIMING CLOSED  WNS=$best_wns ns"
} else {
    puts "\n  STATUS: TIMING VIOLATION  WNS=$best_wns ns"
    puts "  -> See /tmp/mdi_${phase_tag}_timing.rpt for path analysis"
}
puts "======================================================================"
close_project
