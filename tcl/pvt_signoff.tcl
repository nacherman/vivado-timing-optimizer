#============================================================================
# File:     tcl/pvt_signoff.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-27
#
# Description:
#   Multi-corner PVT (Process/Voltage/Temperature) timing sign-off for XC7Z010.
#   Checks BOTH setup (slow corner) and hold (fast corner) after post-route
#   optimizations, especially after lut_pin_swap.tcl (which forces signals to
#   I5 — the fastest LUT input pin — and may tighten hold margins).
#
#   Without this check, optimizing for WNS (setup) can create hold violations
#   that only appear on the fast silicon corner (FF process, low temperature,
#   high voltage) — which still causes functional failures in production.
#
#   Reports:
#   1. Setup analysis  (slow corner,  delay_type=max)  — WNS, TNS, failing endpoints
#   2. Hold analysis   (fast corner,  delay_type=min)  — WHS, THS, failing endpoints
#   3. JSON summary for CI gate: fails if WNS < 0 OR WHS < hold_guard
#
# Usage (after route_design + phys_opt_design + lut_pin_swap):
#   source tcl/pvt_signoff.tcl
#
# Optional overrides:
#   set pvt_hold_guard_ns  0.0   ;# minimum acceptable WHS (default: 0.0 ns)
#   set pvt_max_paths      50    ;# paths to report per corner
#   set pvt_out_dir        /tmp  ;# output directory for reports
#   set pvt_tag            ""    ;# tag suffix for report filenames
#============================================================================

# ---- configurable parameters -----------------------------------------------
if {![info exists pvt_hold_guard_ns]}  { set pvt_hold_guard_ns 0.0 }
if {![info exists pvt_max_paths]}      { set pvt_max_paths     50 }
if {![info exists pvt_out_dir]}        { set pvt_out_dir       /tmp }
if {![info exists pvt_tag]}            { set pvt_tag           "" }

set pvt_script "pvt_signoff"

# ---- build report filenames ------------------------------------------------
set tag_suffix [expr {$pvt_tag ne "" ? "_$pvt_tag" : ""}]
set rpt_setup  "$pvt_out_dir/vtopt_pvt_setup${tag_suffix}.rpt"
set rpt_hold   "$pvt_out_dir/vtopt_pvt_hold${tag_suffix}.rpt"
set rpt_json   "$pvt_out_dir/vtopt_pvt_summary${tag_suffix}.json"

puts "INFO \[$pvt_script\] Multi-corner PVT sign-off"
puts "  Max paths: $pvt_max_paths"
puts "  Hold guard: $pvt_hold_guard_ns ns"
puts "  Output dir: $pvt_out_dir"

# ---- helper: parse WNS/TNS/WHS/THS from timing summary string --------------
proc pvt_parse_summary {rpt_text} {
    set wns 999.0; set tns 0.0; set whs 999.0; set ths 0.0
    set fail_ep 0

    if {[regexp {WNS\(ns\)\s+([-\d.]+)\s+([-\d.]+)\s+(\d+)} $rpt_text -> w t nfail]} {
        set wns $w; set tns $t; set fail_ep $nfail
    }
    if {[regexp {WHS\(ns\)\s+([-\d.]+)\s+([-\d.]+)} $rpt_text -> wh th]} {
        set whs $wh; set ths $th
    }
    return [list $wns $tns $whs $ths $fail_ep]
}

# ---- 1. Setup analysis (slow corner, delay_type=max) -----------------------
puts "INFO \[$pvt_script\] Running setup analysis (slow corner)..."
report_timing_summary \
    -delay_type max \
    -max_paths $pvt_max_paths \
    -check_timing_verbose \
    -file $rpt_setup \
    -quiet
set setup_rpt [read [open $rpt_setup r]]
close [open $rpt_setup r]
lassign [pvt_parse_summary $setup_rpt] wns tns whs_s ths_s fail_ep_setup

puts "  Setup: WNS=$wns ns, TNS=$tns ns, Failing=$fail_ep_setup endpoints"

# ---- 2. Hold analysis (fast corner, delay_type=min) ------------------------
puts "INFO \[$pvt_script\] Running hold analysis (fast corner)..."
report_timing_summary \
    -delay_type min \
    -max_paths $pvt_max_paths \
    -file $rpt_hold \
    -quiet
set hold_rpt [read [open $rpt_hold r]]
close [open $rpt_hold r]
lassign [pvt_parse_summary $hold_rpt] wns_h tns_h whs ths fail_ep_hold

puts "  Hold:  WHS=$whs ns, THS=$ths ns, Failing=$fail_ep_hold endpoints"

# ---- 3. Worst 10 failing paths (both corners) ------------------------------
if {$fail_ep_setup > 0} {
    puts "INFO \[$pvt_script\] Top setup violations:"
    set spaths [get_timing_paths -slack_lesser_than 0 -max_paths 5 \
        -delay_type max -quiet]
    foreach p $spaths {
        set slack [get_property SLACK $p]
        set src   [get_property STARTPOINT_PIN $p -quiet]
        set dst   [get_property ENDPOINT_PIN   $p -quiet]
        puts "  SETUP  slack=[format %+.3f $slack] ns  $src → $dst"
    }
}

if {$fail_ep_hold > 0} {
    puts "INFO \[$pvt_script\] Top hold violations:"
    set hpaths [get_timing_paths -slack_lesser_than 0 -max_paths 5 \
        -delay_type min -quiet]
    foreach p $hpaths {
        set slack [get_property SLACK $p]
        set src   [get_property STARTPOINT_PIN $p -quiet]
        set dst   [get_property ENDPOINT_PIN   $p -quiet]
        puts "  HOLD   slack=[format %+.3f $slack] ns  $src → $dst"
    }
}

# ---- 4. JSON summary -------------------------------------------------------
set pass_setup [expr {$wns >= 0 ? "true" : "false"}]
set pass_hold  [expr {$whs >= $pvt_hold_guard_ns ? "true" : "false"}]
set overall    [expr {($pass_setup eq "true" && $pass_hold eq "true") ? "PASS" : "FAIL"}]

set json_content "\{
  \"wns_ns\": $wns,
  \"tns_ns\": $tns,
  \"whs_ns\": $whs,
  \"ths_ns\": $ths,
  \"failing_setup_endpoints\": $fail_ep_setup,
  \"failing_hold_endpoints\":  $fail_ep_hold,
  \"pass_setup\": $pass_setup,
  \"pass_hold\":  $pass_hold,
  \"hold_guard_ns\": $pvt_hold_guard_ns,
  \"overall\": \"$overall\",
  \"rpt_setup\": \"$rpt_setup\",
  \"rpt_hold\":  \"$rpt_hold\"
\}"

set fh [open $rpt_json w]
puts $fh $json_content
close $fh

# ---- 5. Final verdict -------------------------------------------------------
puts ""
puts "INFO \[$pvt_script\] ====================================="
puts "INFO \[$pvt_script\] PVT Sign-off Result: $overall"
puts "  Setup (slow corner): WNS=$wns ns  [expr {$wns >= 0 ? \"PASS\" : \"FAIL\"}]"
puts "  Hold  (fast corner): WHS=$whs ns  [expr {$whs >= $pvt_hold_guard_ns ? \"PASS\" : \"FAIL\"}]"
puts "  Reports: $rpt_setup"
puts "           $rpt_hold"
puts "           $rpt_json"
puts "INFO \[$pvt_script\] ====================================="

if {$overall eq "FAIL"} {
    if {$wns < 0} {
        puts "ERROR \[$pvt_script\] Setup timing closure FAILED (WNS=$wns ns)"
        puts "  Fix: run more phys_opt / critical_path_surgery iterations"
    }
    if {$whs < $pvt_hold_guard_ns} {
        puts "ERROR \[$pvt_script\] Hold timing violation (WHS=$whs ns < guard=$pvt_hold_guard_ns ns)"
        puts "  Fix: reduce lut_pin_swap aggressiveness or source tcl/hold_fix.tcl"
    }
}
