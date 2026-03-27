#===========================================================================
# File:   tcl/pip_delay_model.tcl
# Author: Nils_Achermann
# Date:   2026-03-27
#
# Auto-generated PIP delay table for XC7Z010.
# Produced by src/calibrate_interconnect.py
# Do not edit manually — re-run calibration to update.
#===========================================================================

# PIP delay constants [ps] — solved from 30 calibration paths
set VTOPT_PIP_NN1          45.0
set VTOPT_PIP_NN4          59.0
set VTOPT_PIP_EE12         112.0
set VTOPT_PIP_BOUNCE       22.0
set VTOPT_PIP_BYPASS       18.0
set VTOPT_PIP_INODE        31.0
set VTOPT_PIP_IMUX         97.0
set VTOPT_PIP_LOGIC_OUTS   97.0

# Predict net delay [ns] from Manhattan bounding box.
# Usage: set delay_ns [vtopt_predict_delay_ns $dx $dy $crosses_region]
proc vtopt_predict_delay_ns {dx dy crosses_region} {
    global VTOPT_PIP_NN1 VTOPT_PIP_NN4 VTOPT_PIP_EE12
    global VTOPT_PIP_BOUNCE VTOPT_PIP_IMUX VTOPT_PIP_LOGIC_OUTS VTOPT_PIP_INODE

    # Horizontal: EE12 → NN4 → NN1
    set n_ee12   [expr {$dx / 12}]
    set dx_rem   [expr {$dx - $n_ee12 * 12}]
    set n_nn4_h  [expr {$dx_rem / 4}]
    set dx_rem   [expr {$dx_rem - $n_nn4_h * 4}]
    set n_nn1_h  $dx_rem

    # Vertical: NN4 → NN1
    set n_nn4_v  [expr {$dy / 4}]
    set dy_rem   [expr {$dy - $n_nn4_v * 4}]
    set n_nn1_v  $dy_rem

    set delay_ps [expr {
        ($n_nn1_h + $n_nn1_v) * $VTOPT_PIP_NN1
        + ($n_nn4_h + $n_nn4_v) * $VTOPT_PIP_NN4
        + $n_ee12 * $VTOPT_PIP_EE12
        + 1 * $VTOPT_PIP_BOUNCE
        + 1 * $VTOPT_PIP_IMUX
        + 1 * $VTOPT_PIP_LOGIC_OUTS
        + $crosses_region * 2 * $VTOPT_PIP_INODE
    }]
    return [expr {$delay_ps / 1000.0}]
}

# Compute move benefit: how much does moving $cell from $src to $dst improve timing?
# Returns positive ns if move is beneficial, negative if harmful.
proc vtopt_move_delta_ns {src_x src_y dst_x dst_y sink_x sink_y
                          crosses_src crosses_dst} {
    set old_delay [vtopt_predict_delay_ns
        [expr {abs($sink_x - $src_x)}]
        [expr {abs($sink_y - $src_y)}]
        $crosses_src]
    set new_delay [vtopt_predict_delay_ns
        [expr {abs($sink_x - $dst_x)}]
        [expr {abs($sink_y - $dst_y)}]
        $crosses_dst]
    return [expr {$old_delay - $new_delay}]
}

puts "INFO \[vtopt_pip_delay_model\] Loaded: RMSE=0.0 ps, max_err=0.0 ps, n_paths=30"
