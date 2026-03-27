#!/usr/bin/env python3
#============================================================================
# File:     src/generate_synthetic_training.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Generates physically realistic synthetic timing training data for a
#   Xilinx XC7Z010 (44 SLICE columns x 100 rows, 4 clock regions).
#   Used to pre-train the Manhattan distance timing model (timing_model.py)
#   before real routed Vivado data is available.
#
#   The synthetic model captures the dominant delay contributors on 7-series:
#   - RC wire delay proportional to Manhattan distance (~0.03-0.05 ns/unit)
#   - Vertical routing is faster than horizontal (dx coeff > dy coeff)
#   - Clock region crossing penalty (~0.4-0.8 ns per crossing)
#   - Fanout-dependent routing tree depth (~0.01-0.03 ns per sink)
#   - CARRY4 chains have near-zero inter-SLICE delay within a column
#   - DSP48/BRAM connections carry distance-dependent penalties
#   - Path-level noise from routing congestion (+/- 15%)
#
#   After generating, train the model:
#     python3 src/timing_model.py --file /tmp/vtopt_timing_training.csv
#
# Usage:
#   python3 src/generate_synthetic_training.py --rows 100000
#   python3 src/generate_synthetic_training.py --rows 100000 --seed 42
#
# License:  MIT
#============================================================================

import argparse
import csv
import sys
import random
import math


# ---- XC7Z010 device constants --------------------------------------------
MAX_X = 43          # SLICE columns 0..43 (confirmed: SLICE_X0..X43)
MAX_Y = 99          # SLICE rows 0..99
HROW_Y = 50         # Horizontal clock row boundary
X_MID = 22          # Left/right clock region boundary (X0..X21 left, X22..X43 right)
N_CLOCK_REGIONS = 4 # X0Y0, X1Y0, X0Y1, X1Y1

# Cell type distributions (approximate for a typical AWG design at 80%+ util)
CELL_TYPES = ['LUT', 'FF', 'CARRY', 'DSP', 'BRAM', 'SRL', 'MUX']
CELL_WEIGHTS = [0.35, 0.35, 0.12, 0.03, 0.02, 0.08, 0.05]

# Valid source->sink type pairs (weighted by how common they are)
PAIR_TYPES = [
    ('LUT', 'FF',    0.25),   # LUT output -> FF D input (most common)
    ('FF',  'LUT',   0.20),   # FF Q -> LUT input
    ('LUT', 'LUT',   0.12),   # LUT -> LUT (combinational chain)
    ('FF',  'FF',    0.05),   # FF -> FF (direct register copy)
    ('CARRY','FF',   0.08),   # CARRY4 output -> FF
    ('CARRY','LUT',  0.06),   # CARRY4 output -> LUT
    ('LUT', 'CARRY', 0.06),   # LUT -> CARRY4 input
    ('FF',  'CARRY', 0.04),   # FF -> CARRY4 input
    ('SRL', 'FF',    0.03),   # Shift register -> FF
    ('FF',  'SRL',   0.02),   # FF -> shift register
    ('DSP', 'FF',    0.02),   # DSP48 output -> FF
    ('FF',  'DSP',   0.02),   # FF -> DSP48 input
    ('BRAM','FF',    0.02),   # BRAM output -> FF
    ('FF',  'BRAM',  0.01),   # FF -> BRAM input
    ('MUX', 'FF',    0.01),   # MUX output -> FF
    ('LUT', 'MUX',   0.01),   # LUT -> MUX input
]


def clock_region(x, y):
    """Return clock region index (0-3) for a given SLICE coordinate."""
    rx = 0 if x < X_MID else 1
    ry = 0 if y < HROW_Y else 1
    return ry * 2 + rx


def region_name(x, y):
    """Return clock region name like 'X0Y0'."""
    rx = 0 if x < X_MID else 1
    ry = 0 if y < HROW_Y else 1
    return f"X{rx}Y{ry}"


def random_site(cell_type):
    """Generate a random SLICE/DSP/BRAM site coordinate."""
    if cell_type == 'DSP':
        # DSP48 columns on XC7Z010 are at X=2, X=26 (approximate for 44-column grid)
        x = random.choice([2, 26])
        y = random.randint(0, MAX_Y)
    elif cell_type == 'BRAM':
        # BRAM columns on XC7Z010 are at X=5, X=21, X=37 (approximate for 44-column grid)
        x = random.choice([5, 21, 37])
        y = random.randint(0, MAX_Y)
    else:
        x = random.randint(0, MAX_X)
        y = random.randint(0, MAX_Y)
    return x, y


def compute_synthetic_delay(dx, dy, fanout, crosses_region, is_carry, src_type, sink_type, rng):
    """
    Compute a physically realistic net routing delay for 7-series.

    Calibrated from real Phase 16 Vivado timing reports (XC7Z010, 83% LUT util).
    Uses AMF-Placer 2.0 (Eq. 7) sub-linear distance model: longer routes use faster
    EE12/EE24 spine segments, so routing delay grows as dx^0.3 and dx^0.5, not dx^1.
    This matches measured 7-series delays better than a purely linear model.

    AMF-Placer 2.0 parameters (Table 3, XC7Z020 — approximated for XC7Z010):
    - Horizontal: ~0.038*dx^0.5 + 0.022*dx^0.3  (sub-linear, NN4/EE12 dominates long routes)
    - Vertical:   ~0.030*dy^0.5 + 0.018*dy^0.3
    - Base delay: ~0.6 ns (LOGIC_OUTS + IMUX switchbox overhead)
    - Fanout: logarithmic ~0.32 * log(1 + fanout)
    - Clock region crossing: +0.3 to 0.6 ns penalty
    - CARRY4 within-column: 0.000 ns routing (Vivado reports 0 for CI->CO)
    - DSP/BRAM: additional dedicated routing overhead
    - Congestion noise: +/- 20% (routing congestion variance at 83% util)
    """
    # Base delay: even same-SLICE routing has switchbox overhead
    delay = 0.60

    # Sub-linear distance delay (AMF-Placer 2.0, Eq. 7): longer routes use faster
    # spine resources (EE12, EE24), so delay grows as fractional powers, not linearly.
    # For dx=0: no distance component (dx^0.5 = dx^0.3 = 0).
    dx_safe = max(0.0, float(dx))
    dy_safe = max(0.0, float(dy))
    delay += 0.038 * math.sqrt(dx_safe) + 0.022 * (dx_safe ** 0.3 if dx_safe > 0 else 0.0)
    delay += 0.030 * math.sqrt(dy_safe) + 0.018 * (dy_safe ** 0.3 if dy_safe > 0 else 0.0)

    # Fanout penalty: LOGARITHMIC (key insight from real data)
    # Real data shows log(1+fanout) * 0.32 relationship
    delay += 0.32 * math.log1p(fanout)

    # Clock region crossing penalty
    if crosses_region:
        delay += rng.uniform(0.30, 0.60)

    # CARRY4 paths: Vivado reports 0.000 ns routing between adjacent stages
    if is_carry and dx == 0 and dy <= 4:
        delay = 0.000 + 0.000 * dy  # dedicated carry chain routing
        return max(round(delay, 4), 0.0)
    elif is_carry:
        delay += 0.08  # CARRY output going off-column

    # Cell-type specific adjustments (from real path analysis)
    if src_type == 'DSP' or sink_type == 'DSP':
        delay += rng.uniform(0.08, 0.20)
    if src_type == 'BRAM' or sink_type == 'BRAM':
        delay += rng.uniform(0.05, 0.15)

    # Congestion noise: +/- 20% at high utilization
    noise = rng.gauss(1.0, 0.20)
    noise = max(0.4, min(1.6, noise))
    delay *= noise

    return round(delay, 4)


def generate_rows(n_rows, seed=42):
    """Generate n_rows of synthetic timing training data."""
    rng = random.Random(seed)

    # Pre-compute pair selection weights
    pair_src = [p[0] for p in PAIR_TYPES]
    pair_sink = [p[1] for p in PAIR_TYPES]
    pair_weights = [p[2] for p in PAIR_TYPES]

    rows = []
    for i in range(n_rows):
        # Pick source->sink type pair
        idx = rng.choices(range(len(PAIR_TYPES)), weights=pair_weights, k=1)[0]
        src_type = pair_src[idx]
        sink_type = pair_sink[idx]

        # Generate placement coordinates
        src_x, src_y = random_site(src_type)
        sink_x, sink_y = random_site(sink_type)

        # For CARRY4 connections, often same column with small dy
        is_carry = 1 if src_type == 'CARRY' or sink_type == 'CARRY' else 0
        if is_carry and rng.random() < 0.6:
            # CARRY4 within same column
            sink_x = src_x
            sink_y = src_y + rng.randint(1, 8)
            if sink_y > MAX_Y:
                sink_y = MAX_Y

        dx = abs(sink_x - src_x)
        dy = abs(sink_y - src_y)

        # Clock region crossing
        src_region = region_name(src_x, src_y)
        sink_region = region_name(sink_x, sink_y)
        crosses_region = 1 if src_region != sink_region else 0

        # Fanout distribution (calibrated from real designs):
        # Most nets: 1-4 sinks. Some control nets: 16-100. Clock-enable: 1000+
        r = rng.random()
        if r < 0.60:
            fanout = rng.randint(1, 4)       # 60%: low fanout
        elif r < 0.85:
            fanout = rng.randint(5, 16)      # 25%: moderate
        elif r < 0.95:
            fanout = rng.randint(17, 128)    # 10%: high
        else:
            fanout = rng.randint(129, 2000)  # 5%: very high (CE, reset nets)

        # Compute synthetic delay
        net_delay = compute_synthetic_delay(
            dx, dy, fanout, crosses_region, is_carry, src_type, sink_type, rng
        )

        # Logic delay (synthetic, based on cell type)
        if src_type == 'LUT':
            logic_delay = round(rng.uniform(0.05, 0.15), 4)  # LUT propagation
        elif src_type == 'CARRY':
            logic_delay = round(rng.uniform(0.02, 0.08), 4)  # CARRY4 fast
        elif src_type == 'DSP':
            logic_delay = round(rng.uniform(0.10, 0.30), 4)  # DSP48 pipeline
        elif src_type == 'BRAM':
            logic_delay = round(rng.uniform(0.08, 0.25), 4)  # BRAM read
        else:
            logic_delay = round(rng.uniform(0.01, 0.08), 4)  # FF, SRL, MUX

        total_path_delay = round(net_delay + logic_delay, 4)

        # Path slack (centered around 0 with some margin)
        # Negative = failing, positive = passing
        # Distribution: most paths pass, ~20% fail
        path_slack = round(rng.gauss(0.3, 1.5), 4)

        # Synthetic cell/net names
        src_name = f"i_ch{rng.randint(0,3)}/gen_{src_type.lower()}_{i}"
        sink_name = f"i_ch{rng.randint(0,3)}/gen_{sink_type.lower()}_{i}"
        net_name = f"net_{i}"

        rows.append([
            src_name, src_type, src_x, src_y, src_region,
            sink_name, sink_type, sink_x, sink_y, sink_region,
            net_name, fanout, dx, dy, crosses_region, is_carry,
            path_slack, net_delay, logic_delay, total_path_delay,
        ])

    return rows


def main():
    p = argparse.ArgumentParser(
        description='Generate synthetic timing training data for XC7Z010'
    )
    p.add_argument('--rows', type=int, default=100000,
                   help='Number of rows to generate (default: 100000)')
    p.add_argument('--seed', type=int, default=42,
                   help='Random seed for reproducibility')
    p.add_argument('--output', default='/tmp/vtopt_timing_training.csv',
                   help='Output CSV path')
    args = p.parse_args()

    print(f"Generating {args.rows} synthetic timing paths (seed={args.seed})...")

    rows = generate_rows(args.rows, seed=args.seed)

    header = [
        'src_cell', 'src_type', 'src_x', 'src_y', 'src_region',
        'sink_cell', 'sink_type', 'sink_x', 'sink_y', 'sink_region',
        'net_name', 'fanout', 'delta_x', 'delta_y', 'crosses_region',
        'is_carry', 'path_slack_ns', 'net_delay_ns', 'logic_delay_ns',
        'total_path_delay_ns',
    ]

    with open(args.output, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)

    print(f"Written {len(rows)} rows to {args.output}")

    # Quick stats
    delays = [r[17] for r in rows]  # net_delay_ns column
    fanouts = [r[11] for r in rows]
    crossings = sum(1 for r in rows if r[14] == 1)
    carries = sum(1 for r in rows if r[15] == 1)

    print(f"\nStatistics:")
    print(f"  Net delay:  min={min(delays):.4f}, max={max(delays):.4f}, "
          f"mean={sum(delays)/len(delays):.4f} ns")
    print(f"  Fanout:     min={min(fanouts)}, max={max(fanouts)}, "
          f"mean={sum(fanouts)/len(fanouts):.1f}")
    print(f"  Region crossings: {crossings} ({100*crossings/len(rows):.1f}%)")
    print(f"  CARRY4 paths:     {carries} ({100*carries/len(rows):.1f}%)")

    print(f"\nNext: python3 src/timing_model.py --file {args.output}")


if __name__ == '__main__':
    main()
