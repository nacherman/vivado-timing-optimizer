#============================================================================
# File:     tcl/incremental_build.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Incremental implementation checkpoint save/restore.
#   After a successful build, save a golden DCP.  Subsequent runs with
#   minor RTL changes reuse the golden placement, cutting impl time 40-70%.
#
# Provides two procs:
#   vtopt_save_checkpoint  ?dir?   -- saves impl_1 DCP to checkpoints/
#   vtopt_apply_checkpoint ?dir?   -- sets incremental mode on impl_1
#
# Usage:
#   # After first good build:
#   source tcl/incremental_build.tcl
#   vtopt_save_checkpoint
#
#   # Before re-impl with small RTL change:
#   source tcl/incremental_build.tcl
#   vtopt_apply_checkpoint
#   launch_runs impl_1 -to_step write_bitstream -jobs 8
#============================================================================

proc vtopt_save_checkpoint {{ckpt_dir "checkpoints"}} {
    file mkdir $ckpt_dir
    set ts    [clock format [clock seconds] -format "%Y%m%d_%H%M%S"]
    set dest  "${ckpt_dir}/impl_golden.dcp"
    set dated "${ckpt_dir}/impl_${ts}.dcp"

    # Open impl_1 if not already open
    if {[catch {current_design}]} {
        open_run impl_1
    }
    write_checkpoint -force $dest
    file copy -force $dest $dated
    puts "INFO \[incr_build\] Checkpoint saved:"
    puts "  Golden : $dest"
    puts "  Dated  : $dated"
}

proc vtopt_apply_checkpoint {{ckpt_dir "checkpoints"}} {
    set ckpt "${ckpt_dir}/impl_golden.dcp"
    if {![file exists $ckpt]} {
        puts "ERROR \[incr_build\] Golden checkpoint not found: $ckpt"
        puts "  Run vtopt_save_checkpoint first after a successful build."
        return 0
    }
    set_property INCREMENTAL_CHECKPOINT $ckpt [get_runs impl_1]
    puts "INFO \[incr_build\] Incremental checkpoint applied: $ckpt"
    puts "  Next impl_1 run will reuse existing placement where possible."
    return 1
}
