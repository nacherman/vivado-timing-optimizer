#============================================================================
# File:     tcl/build_optimized.tcl
# Author:   Nils_Achermann
# Version:  2.0
# Date:     2026-03-26
#
# Description:
#   Main orchestrator for the vivado-timing-optimizer framework (v2.0).
#   Implements a 14-stage escalating pipeline that applies progressively
#   more aggressive optimization until WNS >= 0 ns or all stages exhausted.
#
#   Pipeline (stop early when WNS >= 0):
#   ┌─ PRE-IMPLEMENTATION ──────────────────────────────────────
#   │  1. synth_design (retiming + flatten)
#   │  2. report_qor_suggestions → auto-fixable advice
#   │  3. opt_design -control_set_merge → reduce control sets
#   │  4. Export netlist graph → graph_analyzer.py
#   │     (spectral bisection, Louvain clustering, fanout analysis)
#   │  5. Cell replication (high-fanout cross-region FFs)
#   │  6. Evict non-critical 100 MHz logic to die edges
#   │  7. I/O-aware pblock assignment
#   │  8. Graph-derived micro-pblock constraints (all IS_SOFT TRUE)
#   ├─ IMPLEMENTATION ──────────────────────────────────────────
#   │  8a. Clock over-constraining hooks (pre-place tighten, pre-route relax)
#   │  9.  4 parallel directive runs
#   │  10. Promote best WNS winner
#   ├─ POST-ROUTE FIXES (escalating, stop when WNS >= 0) ──────
#   │  11. LUT pin swap (I5 fast-pin optimization)
#   │  12. Critical path surgery (ML-scored cell movement)
#   │  13. RapidWright ECO (fanout split, LUT combine)
#   │  14. Force-directed placement refinement (CARRY4-aware)
#   └─ FINALIZE ─────────────────────────────────────────────────
#    15. Save golden checkpoint + WNS regression report
#
# Usage:
#   vivado -mode batch \
#     -source tcl/build_optimized.tcl \
#     -tclargs <project.xpr> [<phase_tag>] [<pblock_instances...>]
#
# Environment variables:
#   VTOPT_SKIP_SYNTH=1        Skip synthesis
#   VTOPT_SKIP_ANALYSIS=1     Skip Python graph analysis (stages 4-5,8)
#   VTOPT_SKIP_POSTROUTE=1    Skip post-route fixes (stages 11-14)
#   VTOPT_JOBS=4              Jobs per run
#   VTOPT_MAX_SURGERY=20      Max cells to move in surgery
#   VTOPT_DRY_RUN=1           Dry-run post-route fixes (report only)
#============================================================================

# ---- arguments -----------------------------------------------------------
set xpr_path  [lindex $argv 0]
set phase_tag [expr {[llength $argv] > 1 ? [lindex $argv 1] : "build"}]
set pblock_instances [lrange $argv 2 end]
set skip_synth    [expr {[info exists env(VTOPT_SKIP_SYNTH)]     && $env(VTOPT_SKIP_SYNTH)     eq "1"}]
set skip_analysis [expr {[info exists env(VTOPT_SKIP_ANALYSIS)]  && $env(VTOPT_SKIP_ANALYSIS)  eq "1"}]
set skip_postrt   [expr {[info exists env(VTOPT_SKIP_POSTROUTE)] && $env(VTOPT_SKIP_POSTROUTE) eq "1"}]
set dry_run       [expr {[info exists env(VTOPT_DRY_RUN)]        && $env(VTOPT_DRY_RUN)        eq "1"}]

# Cap jobs per run: floor(nproc / 4), minimum 2
if {[info exists env(VTOPT_JOBS)]} {
    set n_jobs $env(VTOPT_JOBS)
} else {
    set ncpu [exec nproc]
    set n_jobs [expr {max(2, int($ncpu / 4))}]
}

if {[info exists env(VTOPT_MAX_SURGERY)]} {
    set max_surgery $env(VTOPT_MAX_SURGERY)
} else {
    set max_surgery 20
}

# Directive pairings for 4 parallel runs.
# NLM review 2026-03-26: AltSpreadLogic_high is counterproductive for BRAM paths —
# it pushes FSM logic away from fixed BRAM sites, increasing cross-region routing.
# Use ExtraTimingOpt (forces timing passes near fixed macros) and ExtraNetDelay_high
# (adds routing penalty → placer keeps connected cells close to their driver).
set place_directives   {ExtraTimingOpt ExtraNetDelay_high Explore ExtraTimingOpt}
# AggressiveFanoutOpt is NOT valid as STEPS.PHYS_OPT_DESIGN.ARGS.DIRECTIVE property.
# Valid phys_opt directives: Default, Explore, AggressiveExplore, AlternateFlowWithRetiming
set physopt_directives {AggressiveExplore Explore AggressiveExplore AggressiveExplore}
set optdes_directives  {ExploreWithRemap ExploreArea ExploreWithRemap ExploreArea}

set tool_dir [file normalize [file dirname [info script]]]
set python_dir [file normalize "${tool_dir}/../src"]

puts "======================================================================"
puts " vivado-timing-optimizer  v2.0"
puts " Project  : $xpr_path"
puts " Phase tag: $phase_tag"
if {[llength $pblock_instances] > 0} {
    puts " Pblocks  : $pblock_instances"
} else {
    puts " Pblocks  : none"
}
puts " Skip synth: $skip_synth | analysis: $skip_analysis | postroute: $skip_postrt"
puts " Dry run: $dry_run | Jobs/run: $n_jobs | Max surgery: $max_surgery"
puts "======================================================================"

open_project $xpr_path

# ---- helper: get current WNS from open design ----------------------------
proc vtopt_get_wns {} {
    set worst_path [get_timing_paths -max_paths 1 -slack_lesser_than 0 -quiet]
    if {[llength $worst_path] > 0} {
        return [expr {double([get_property SLACK $worst_path])}]
    }
    set best_path [get_timing_paths -max_paths 1 -quiet]
    if {[llength $best_path] > 0} {
        return [expr {double([get_property SLACK $best_path])}]
    }
    return 0.0
}

# ============================================================================
# STAGE 1: Synthesis
# ============================================================================
puts "\n===== STAGE 1: Synthesis ====="
set synth_prog    [get_property PROGRESS      [get_runs synth_1]]
set synth_refresh [get_property NEEDS_REFRESH [get_runs synth_1]]
if {$skip_synth} {
    puts "INFO: Synthesis skipped (VTOPT_SKIP_SYNTH=1)."
} elseif {$synth_prog eq "100%" && !$synth_refresh} {
    puts "INFO: Synthesis already complete and up to date."
} else {
    puts "INFO: Resetting synth_1 and launching synthesis."
    reset_run synth_1
    set_property -name {STEPS.SYNTH_DESIGN.ARGS.MORE OPTIONS} \
        -value {} -objects [get_runs synth_1]
    set_property STEPS.SYNTH_DESIGN.ARGS.RETIMING          true    [get_runs synth_1]
    set_property STEPS.SYNTH_DESIGN.ARGS.FLATTEN_HIERARCHY rebuilt [get_runs synth_1]
    launch_runs synth_1 -jobs $n_jobs
    wait_on_run synth_1
    if {[get_property PROGRESS [get_runs synth_1]] ne "100%"} {
        error "Synthesis failed — aborting"
    }
}

# ============================================================================
# STAGE 2: QoR Suggestions
# ============================================================================
puts "\n===== STAGE 2: QoR Suggestions ====="
open_run synth_1 -name synth_nl
catch {
    report_qor_suggestions -file "/tmp/vtopt_${phase_tag}_qor_suggest.rpt"
    puts "  QoR suggestions: /tmp/vtopt_${phase_tag}_qor_suggest.rpt"
} qor_err
if {$qor_err ne ""} {
    puts "  QoR suggestions not available: $qor_err"
}

# ============================================================================
# STAGE 3: Control Set Reduction
# ============================================================================
puts "\n===== STAGE 3: Control Set Reduction ====="
catch {
    opt_design -directive ExploreArea -control_set_merge
    puts "  Control set merge complete."
} cs_err
if {$cs_err ne ""} {
    puts "  Control set merge failed (continuing): $cs_err"
}

# ============================================================================
# STAGE 4: Netlist Graph Analysis (Python)
# ============================================================================
puts "\n===== STAGE 4: Netlist Graph Analysis ====="
if {$skip_analysis} {
    puts "INFO: Graph analysis skipped (VTOPT_SKIP_ANALYSIS=1)."
} else {
    # Export netlist graph for Python analysis
    puts "  Exporting netlist graph..."
    set nge_output "/tmp/vtopt_${phase_tag}_netlist_graph.csv"
    source ${tool_dir}/netlist_graph_export.tcl

    # Run Python graph analyzer
    puts "  Running graph_analyzer.py..."
    catch {
        exec python3 ${python_dir}/graph_analyzer.py \
            --file $nge_output \
            --out-json /tmp/vtopt_${phase_tag}_graph_analysis.json \
            --out-tcl /tmp/vtopt_${phase_tag}_micro_pblocks.tcl \
            --period 5.0 --lambda 20.0
    } ga_result
    puts "  Graph analysis: $ga_result"

    # Run cell replication analysis
    puts "  Running cell_replication.py..."
    catch {
        exec python3 ${python_dir}/cell_replication.py \
            --file $nge_output \
            --out-tcl /tmp/vtopt_${phase_tag}_replication.tcl \
            --out-json /tmp/vtopt_${phase_tag}_replication.json
    } cr_result
    puts "  Cell replication: $cr_result"
}

# ============================================================================
# STAGE 5: Cell Replication (pre-placement)
# ============================================================================
puts "\n===== STAGE 5: Cell Replication ====="
if {$skip_analysis} {
    puts "INFO: Cell replication skipped (VTOPT_SKIP_ANALYSIS=1)."
} else {
    set repl_script "/tmp/vtopt_${phase_tag}_replication.tcl"
    if {[file exists $repl_script]} {
        catch {
            source $repl_script
        } repl_err
        if {$repl_err ne ""} {
            puts "  Cell replication warning: $repl_err"
        }
    } else {
        puts "  No replication script found — skipping."
    }
}

# ============================================================================
# STAGE 6: Evict Non-Critical Logic
# ============================================================================
puts "\n===== STAGE 6: Evict Non-Critical Logic ====="
catch {
    source ${tool_dir}/evict_non_critical.tcl
} evict_err
if {$evict_err ne ""} {
    puts "  Eviction warning: $evict_err"
}

# ============================================================================
# STAGE 7: I/O-Aware Pblock Assignment
# ============================================================================
puts "\n===== STAGE 7: Pblock Floorplan ====="
if {[llength $pblock_instances] > 0} {
    source ${tool_dir}/pblock_auto.tcl
    puts "  Pblocks applied for: $pblock_instances"
} else {
    puts "  No pblock instances — skipping."
}

# ============================================================================
# STAGE 8: Graph-Derived Micro-Pblock Constraints
# ============================================================================
puts "\n===== STAGE 8: Micro-Pblock Constraints ====="
if {$skip_analysis} {
    puts "INFO: Micro-pblocks skipped (VTOPT_SKIP_ANALYSIS=1)."
} else {
    set mpb_script "/tmp/vtopt_${phase_tag}_micro_pblocks.tcl"
    if {[file exists $mpb_script]} {
        catch {
            source $mpb_script
        } mpb_err
        if {$mpb_err ne ""} {
            puts "  Micro-pblock warning: $mpb_err"
        }
    } else {
        puts "  No micro-pblock script found — skipping."
    }
}

close_design

# ============================================================================
# STAGES 8a-10: Parallel Implementation + WNS Selection
# ============================================================================
puts "\n===== STAGE 9: Configure & Launch Parallel Impl Runs ====="
set run_names {}
for {set s 0} {$s < [llength $place_directives]} {incr s} {
    set rname     "impl_vtopt_${s}"
    set place_d   [lindex $place_directives   $s]
    set physopt_d [lindex $physopt_directives $s]
    set optdes_d  [lindex $optdes_directives  $s]

    if {[llength [get_runs $rname -quiet]] > 0} {
        reset_run $rname
    } else {
        create_run $rname -parent_run synth_1 \
            -flow {Vivado Implementation 2024}
    }
    set_property strategy Performance_ExplorePostRoutePhysOpt [get_runs $rname]
    set_property STEPS.OPT_DESIGN.ARGS.DIRECTIVE      $optdes_d  [get_runs $rname]
    set_property STEPS.PLACE_DESIGN.ARGS.DIRECTIVE    $place_d   [get_runs $rname]
    set_property STEPS.PHYS_OPT_DESIGN.ARGS.DIRECTIVE $physopt_d [get_runs $rname]
    set_property STEPS.ROUTE_DESIGN.ARGS.DIRECTIVE    AggressiveExplore [get_runs $rname]
    set_property STEPS.POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED      true  [get_runs $rname]
    set_property STEPS.POST_ROUTE_PHYS_OPT_DESIGN.ARGS.DIRECTIVE \
        $physopt_d [get_runs $rname]

    # Stage 8a: Clock over-constraining hooks
    set_property STEPS.PLACE_DESIGN.TCL.PRE  ${tool_dir}/overconstrain.tcl   [get_runs $rname]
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

puts "\n===== STAGE 9: Launching [llength $run_names] parallel runs ====="
foreach rn $run_names { launch_runs $rn -to_step write_bitstream -jobs $n_jobs }
foreach rn $run_names {
    wait_on_run $rn
    puts "  $rn: [get_property PROGRESS [get_runs $rn]]"
}

# ============================================================================
# STAGE 10: WNS Comparison & Promotion
# ============================================================================
puts "\n===== STAGE 10: WNS Comparison ====="
set best_run ""; set best_wns -9999.0; set results {}
foreach rn $run_names {
    if {[get_property PROGRESS [get_runs $rn]] ne "100%"} { continue }
    open_run $rn
    set wns [vtopt_get_wns]
    report_timing_summary -file "/tmp/vtopt_${phase_tag}_${rn}_timing.rpt" \
        -warn_on_violation -quiet
    close_design
    lappend results [list $rn $wns]
    puts "  $rn  WNS=$wns"
    if {$wns > $best_wns} { set best_wns $wns; set best_run $rn }
}

if {$best_run eq ""} {
    puts "ERROR: All implementation runs failed. Cannot promote."
    close_project
    exit 1
}
puts "\n  Winner: $best_run (WNS=$best_wns ns)"

# ============================================================================
# POST-ROUTE FIXES (stages 11-14, escalating, stop when WNS >= 0)
# ============================================================================
if {$best_wns >= 0} {
    puts "\n  Timing already closed — skipping post-route fixes."
} elseif {$skip_postrt} {
    puts "\n  Post-route fixes skipped (VTOPT_SKIP_POSTROUTE=1)."
} else {
    open_run $best_run

    # ---- STAGE 11: LUT Pin Swap ----
    puts "\n===== STAGE 11: LUT Pin Swap ====="
    set lps_dry_run $dry_run
    catch {
        source ${tool_dir}/lut_pin_swap.tcl
    } lps_err
    if {$lps_err ne ""} {
        puts "  LUT pin swap warning: $lps_err"
    }

    set wns_after_lps [vtopt_get_wns]
    puts "  WNS after LUT pin swap: $wns_after_lps ns"
    if {$wns_after_lps > $best_wns} { set best_wns $wns_after_lps }

    if {$best_wns >= 0} {
        puts "  Timing closed after LUT pin swap!"
    } else {
        # ---- STAGE 11b: Useful Skew ----
        # Steal 0.2-0.5 ns from slack-rich paths after pin swap.
        # Runs before surgery so skew appears in the surgery's timing model.
        puts "\n===== STAGE 11b: Useful Skew ====="
        catch {
            source ${tool_dir}/useful_skew.tcl
        } skew_err
        if {$skew_err ne ""} {
            puts "  Useful skew warning: $skew_err"
        }
        set wns_after_skew [vtopt_get_wns]
        puts "  WNS after useful skew: $wns_after_skew ns"
        if {$wns_after_skew > $best_wns} { set best_wns $wns_after_skew }
    }

    if {$best_wns >= 0} {
        puts "  Timing closed after useful skew!"
    } else {
        # ---- STAGE 12: Critical Path Surgery ----
        puts "\n===== STAGE 12: Critical Path Surgery ====="

        # Load PIP delay model (calibrated, <0.01 ns error) if available,
        # else fall back to Manhattan regression timing model.
        set pip_model "${tool_dir}/pip_delay_model.tcl"
        set timing_model "${tool_dir}/timing_model_lut.tcl"
        if {[file exists $pip_model]} {
            source $pip_model
            puts "  Using calibrated PIP delay model (pip_delay_model.tcl)"
        } elseif {[file exists $timing_model]} {
            source $timing_model
        } else {
            puts "  WARNING: No timing model found — using placeholder."
            puts "  Generate: python3 src/calibrate_interconnect.py --use-reference"
        }

        set cps_max_moves $max_surgery
        set cps_dry_run $dry_run
        catch {
            source ${tool_dir}/critical_path_surgery.tcl
        } cps_err
        if {$cps_err ne ""} {
            puts "  Surgery warning: $cps_err"
        }

        set wns_after_surgery [vtopt_get_wns]
        puts "  WNS after surgery: $wns_after_surgery ns"
        if {$wns_after_surgery > $best_wns} { set best_wns $wns_after_surgery }
    }

    if {$best_wns < 0} {
        # ---- STAGE 13: RapidWright ECO ----
        puts "\n===== STAGE 13: RapidWright ECO ====="
        puts "  (ECO via RapidWright requires DCP round-trip)"
        puts "  Run manually if needed:"
        puts "    python3 src/eco_optimizer.py --dcp <impl.dcp> --action fanout-split"
        puts "  Skipping automated ECO in batch mode."
    }

    if {$best_wns < 0} {
        # ---- STAGE 14: Force-Directed Refinement ----
        puts "\n===== STAGE 14: Force-Directed Refinement ====="
        puts "  (Force-directed placement requires full re-implementation)"
        puts "  Run manually if needed:"
        puts "    python3 src/force_directed_refine.py --graph <graph.csv> --placement <placement.csv>"
        puts "  Skipping automated FD in batch mode."
    }

    # Final timing reports
    report_timing_summary -file "/tmp/vtopt_${phase_tag}_timing.rpt" -warn_on_violation
    report_utilization    -file "/tmp/vtopt_${phase_tag}_util.rpt"
    set best_wns [vtopt_get_wns]

    if {$best_wns < 0} {
        puts "\nINFO: Classifying remaining timing violations..."
        source ${tool_dir}/timing_classify.tcl
    }

    close_design
}

# ============================================================================
# STAGE 15: Finalize — Bitstream + Checkpoint + Reports
# ============================================================================
puts "\n===== STAGE 15: Finalize ====="
set proj_dir  [file dirname $xpr_path]
set proj_name [file rootname [file tail $xpr_path]]

open_run $best_run
set top_module [get_property TOP [current_fileset]]
set bit_src    "${proj_dir}/${proj_name}.runs/${best_run}/${top_module}.bit"
set bit_dst    "${proj_dir}/${proj_name}.runs/impl_1/${top_module}.bit"
if {[file exists $bit_src]} {
    file copy -force $bit_src $bit_dst
    puts "  Bitstream: $top_module.bit -> impl_1/"
} else {
    puts "WARNING: bitstream not found at $bit_src"
}

# Save final reports
# Always write final reports
report_timing_summary -file "/tmp/vtopt_${phase_tag}_timing.rpt" -warn_on_violation
report_utilization    -file "/tmp/vtopt_${phase_tag}_util.rpt"

# PVT sign-off: check setup AND hold (fast corner) after all optimizations.
# Critical after lut_pin_swap (I5 is fastest pin — may tighten hold margins).
set pvt_tag $phase_tag
catch {
    source ${tool_dir}/pvt_signoff.tcl
} pvt_err
if {$pvt_err ne ""} {
    puts "  PVT sign-off warning: $pvt_err"
}

# Save incremental checkpoint
source ${tool_dir}/incremental_build.tcl
vtopt_save_checkpoint
close_design

# ---- Results CSV ---------------------------------------------------------
set csv [open "/tmp/vtopt_${phase_tag}_results.csv" w]
puts $csv "run,directive,physopt_directive,wns_ns,winner"
for {set s 0} {$s < [llength $results]} {incr s} {
    set r [lindex $results $s]
    puts $csv "[lindex $r 0],[lindex $place_directives $s],[lindex $physopt_directives $s],[lindex $r 1],\
[expr {[lindex $r 0] eq $best_run ? 1 : 0}]"
}
close $csv

# ---- Parse QoR suggestions (if generated) --------------------------------
catch {
    exec python3 ${python_dir}/parse_qor_suggestions.py \
        --file "/tmp/vtopt_${phase_tag}_qor_suggest.rpt" \
        --out-json "/tmp/vtopt_${phase_tag}_qor_suggest.json"
} qor_parse_err

# ---- Final Summary -------------------------------------------------------
puts "\n======================================================================"
puts " vivado-timing-optimizer v2.0  Summary  phase=$phase_tag"
puts "----------------------------------------------------------------------"
foreach r $results {
    puts "  [format %-28s [lindex $r 0]]  WNS=[lindex $r 1]"
}
puts "----------------------------------------------------------------------"
if {$best_wns >= 0} {
    puts "  STATUS: TIMING CLOSED   WNS=$best_wns ns"
} else {
    puts "  STATUS: VIOLATION       WNS=$best_wns ns"
    puts "  -> /tmp/vtopt_timing_classify.csv"
    puts "  -> Manual escalation: stages 13-14 (ECO, force-directed)"
}
puts ""
puts "  Reports:"
puts "    /tmp/vtopt_${phase_tag}_timing.rpt"
puts "    /tmp/vtopt_${phase_tag}_util.rpt"
puts "    /tmp/vtopt_${phase_tag}_results.csv"
if {[file exists "/tmp/vtopt_${phase_tag}_graph_analysis.json"]} {
    puts "    /tmp/vtopt_${phase_tag}_graph_analysis.json"
}
if {[file exists "/tmp/vtopt_${phase_tag}_qor_suggest.json"]} {
    puts "    /tmp/vtopt_${phase_tag}_qor_suggest.json"
}
puts "======================================================================"
close_project
