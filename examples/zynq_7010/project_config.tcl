#============================================================================
# File:     examples/zynq_7010/project_config.tcl
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Example configuration for a 4-channel design on Zynq XC7Z010.
#   Adapt instance names and project path to your design.
#============================================================================

# Path to your Vivado project
set xpr_path "path/to/myproject.xpr"

# Hierarchy instances to constrain with pblocks
# Each instance gets its own clock region on the device.
set pblock_instances {
    i_channel0
    i_channel1
    i_channel2
    i_channel3
}

# Phase tag for report naming (e.g., "phase05" or a date string)
set phase_tag "phase05"

# ---- Run the optimizer ---------------------------------------------------
source tcl/build_optimized.tcl
