# run_stages_11_12.tcl — Standalone Stage 11/11b/12 driver (non-project mode)
# Loads a post-route physopt DCP and runs LUT pin swap → useful skew → surgery.
#
# Usage:
#   vivado -mode batch -source tcl/run_stages_11_12.tcl \
#     -tclargs <path/to/postroute_physopt.dcp>
#
# Example:
#   cd vivado-timing-optimizer
#   vivado -mode batch -source tcl/run_stages_11_12.tcl \
#     -tclargs ../fpga/projects/ufis_na_awg/ufis_na_awg.runs/impl_vtopt_0/ufis_na_top_postroute_physopt.dcp

set dcp_path [lindex $argv 0]

if {$dcp_path eq "" || ![file exists $dcp_path]} {
    puts "ERROR: DCP not found: '$dcp_path'"
    puts "Usage: vivado -mode batch -source tcl/run_stages_11_12.tcl -tclargs <dcp>"
    exit 1
}

set tool_dir [file dirname [info script]]

proc vtopt_get_wns {} {
    set paths [get_timing_paths -max_paths 1 -nworst 1 -setup -quiet]
    if {[llength $paths] > 0} {
        return [expr {double([get_property SLACK [lindex $paths 0]])}]
    }
    return 0.0
}

puts "\n======================================================================"
puts " vtopt Stage 11/11b/12 Standalone Driver"
puts " DCP: $dcp_path"
puts "======================================================================"

open_checkpoint $dcp_path
set wns_loaded [vtopt_get_wns]
puts "  WNS (loaded): $wns_loaded ns"

# ---- STAGE 11: LUT Pin Swap ----
puts "\n===== STAGE 11: LUT Pin Swap ====="
catch { source ${tool_dir}/lut_pin_swap.tcl } lps_err
if {$lps_err ne ""} { puts "  Warning: $lps_err" }
set wns_after_lps [vtopt_get_wns]
puts "  WNS after LUT pin swap: $wns_after_lps ns"

# ---- STAGE 11b: Useful Skew ----
puts "\n===== STAGE 11b: Useful Skew ====="
catch { source ${tool_dir}/useful_skew.tcl } skew_err
if {$skew_err ne ""} { puts "  Warning: $skew_err" }
set wns_after_skew [vtopt_get_wns]
puts "  WNS after useful skew: $wns_after_skew ns"

# ---- STAGE 12: Critical Path Surgery ----
puts "\n===== STAGE 12: Critical Path Surgery ====="
set pip_model "${tool_dir}/pip_delay_model.tcl"
if {[file exists $pip_model]} {
    source $pip_model
    puts "  Using calibrated PIP delay model"
} else {
    puts "  WARNING: pip_delay_model.tcl not found"
}
set cps_max_moves 50
set cps_dry_run 0
catch { source ${tool_dir}/critical_path_surgery.tcl } cps_err
if {$cps_err ne ""} { puts "  Warning: $cps_err" }
set wns_after_surgery [vtopt_get_wns]
puts "  WNS after surgery: $wns_after_surgery ns"

# ---- Summary ----
puts "\n======================================================================"
puts " RESULTS SUMMARY"
puts "----------------------------------------------------------------------"
puts "  WNS (post-route physopt): $wns_loaded ns"
puts "  WNS after Stage 11 (LUT swap): $wns_after_lps ns"
puts "  WNS after Stage 11b (skew)   : $wns_after_skew ns"
puts "  WNS after Stage 12 (surgery) : $wns_after_surgery ns"
if {$wns_after_surgery >= 0} {
    puts "  STATUS: TIMING CLOSED"
} else {
    puts "  STATUS: VIOLATION REMAINS — escalate to stages 13-14"
}
puts "======================================================================"

report_timing_summary -file "/tmp/vtopt_stage12_timing.rpt" -warn_on_violation
report_utilization    -file "/tmp/vtopt_stage12_util.rpt"
puts "  Reports: /tmp/vtopt_stage12_timing.rpt, /tmp/vtopt_stage12_util.rpt"

close_design
