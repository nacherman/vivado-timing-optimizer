#!/usr/bin/env python3
#============================================================================
# File:     src/force_directed_refine.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Force-directed placement refinement for extreme utilization (>85%).
#   Models critical nets as springs (Hooke's law, K = edge weight) and
#   congestion hotspots as repulsive charges (Coulomb-like).  CARRY4
#   chains are collapsed into single rigid macro-nodes that move as
#   vertical columns.
#
#   This is the "heavy artillery" approach — only used when subsystems
#   1-6 fail to close timing.  It reads the current placement from
#   fd_export_placement.tcl and the netlist graph from
#   netlist_graph_export.tcl, runs a physics simulation, and outputs
#   LOC constraint commands for Vivado via fd_apply_placement.tcl.
#
#   Force model:
#     F_spring_ij = W_ij * (P_j - P_i)         # K = edge weight
#     F_repulse_i = gamma / ||P_i - P_h||^2    # from congestion hotspots
#     F_net_i = sum(F_spring) - sum(F_repulse)
#
#   CARRY4 rigid spine model:
#     - Chain C1..Cn collapsed into single macro-node
#     - Constraint: x_Ck = x_C1, y_Ck = y_C1 + k (strict vertical)
#     - Only base (x, y_base) is a free variable
#     - Chain must not cross HROW boundary (Y=49/50 on XC7Z010)
#
# Usage:
#   python3 tools/force_directed_refine.py \
#     --graph /tmp/vtopt_netlist_graph.csv \
#     --placement /tmp/vtopt_placement.csv \
#     --out-tcl /tmp/vtopt_fd_placement.tcl
#
# Optional:
#   --iterations 200       # max iterations (default: 200)
#   --damping 0.85         # velocity damping (default: 0.85)
#   --repulsion 5.0        # congestion repulsion strength
#   --temperature 1.0      # initial temperature (cooling schedule)
#   --cooldown 0.97        # temperature decay per iteration
#   --congestion-threshold 0.85  # density threshold for hotspot
#   --out-plot /tmp/vtopt_fd_before_after.png
#============================================================================

import argparse
import json
import sys
from pathlib import Path
from collections import defaultdict

import numpy as np
import pandas as pd


# ---- XC7Z010 constants -----------------------------------------------------
# XC7Z010 SLICE grid (from Vivado device query + timing reports 2026-03-26):
#   SLICE_X0..X43, Y0..Y99 (confirmed: SLICE_X24Y44 and SLICE_X16Y49 in timing paths)
#   Clock region boundary (HROW): Y49/Y50
DEVICE_X_MAX = 43   # SLICE_X0..X43 (X22..X43 = right half, X0..X21 = left half)
DEVICE_Y_MAX = 99
HROW_Y = 50  # Clock region boundary (row 49 last in bottom half)
X_MID = 22   # Clock region left/right boundary

# GPlace3 clock region centers (for quadratic pull penalty)
# Each clock region has a center point; cells are pulled toward their region center
# to prevent cross-region scattering during force-directed simulation.
CLOCK_REGION_CENTERS = {
    'X0Y0': (10.5, 24.5),   # center of X=0..21, Y=0..49
    'X1Y0': (32.5, 24.5),   # center of X=22..43, Y=0..49
    'X0Y1': (10.5, 74.5),   # center of X=0..21, Y=50..99
    'X1Y1': (32.5, 74.5),   # center of X=22..43, Y=50..99
}

# GPlace3 clock region penalty strength (Lagrangian multiplier)
# Higher = stronger pull toward region center; too high = overrides spring forces
CLOCK_REGION_PENALTY = 0.15


def get_clock_region(x, y):
    """Return clock region name for a coordinate."""
    rx = 0 if x < X_MID else 1
    ry = 0 if y < HROW_Y else 1
    return f'X{rx}Y{ry}'


# ---- CARRY4 rigid spine model ----------------------------------------------

class CarryChain:
    """Represents a CARRY4 chain as a rigid vertical spine.

    The atomic unit includes:
    - All CARRY4 primitives in the chain (rigid vertical column)
    - All immediate fan-in LUTs driving DI/S pins of any CARRY4 in the chain
      (these LUTs are co-located 0-1 SLICE away and must not be displaced)
    """

    def __init__(self, chain_id, cells, fanin_cells=None):
        """
        Args:
            chain_id: unique identifier
            cells: list of (cell_name, x, y) of CARRY4 primitives, sorted by Y
            fanin_cells: list of cell_names of fan-in LUTs driving DI/S pins;
                         these are locked as part of the atomic spine unit
        """
        self.chain_id = chain_id
        self.cells = sorted(cells, key=lambda c: c[2])  # sort by Y
        self.length = len(cells)
        self.base_x = self.cells[0][1]  # use sorted list (consistent with base_y)
        self.base_y = self.cells[0][2]  # lowest Y in chain
        self.mass = float(self.length)  # heavier chains move less
        # Fan-in LUTs are tracked separately; the force-directed engine must
        # exclude them from individual cell forces (they move with the spine).
        self.fanin_cells = set(fanin_cells) if fanin_cells else set()

    @property
    def cell_names(self):
        return [c[0] for c in self.cells]

    @property
    def all_locked_cells(self):
        """All cell names that are part of this atomic unit (CARRY4 + fanin LUTs)."""
        return set(self.cell_names) | self.fanin_cells

    def get_positions(self):
        """Return current positions of all cells in chain."""
        return [(self.base_x, self.base_y + i) for i in range(self.length)]

    def move(self, dx, dy):
        """Move the entire chain, respecting device boundaries and HROW."""
        new_x = max(0, min(DEVICE_X_MAX, int(round(self.base_x + dx))))
        new_y = max(0, min(DEVICE_Y_MAX - self.length + 1,
                           int(round(self.base_y + dy))))

        # CRITICAL: chain must not cross HROW boundary
        chain_top = new_y + self.length - 1
        if new_y < HROW_Y <= chain_top:
            # Chain would span the boundary — clamp to one side
            if self.base_y < HROW_Y:
                new_y = min(new_y, HROW_Y - self.length)
            else:
                new_y = max(new_y, HROW_Y)

        self.base_x = new_x
        self.base_y = max(0, new_y)


# ---- Congestion density model ----------------------------------------------

def compute_congestion_grid(positions, grid_size_x=30, grid_size_y=100,
                            sigma=3.0):
    """Compute 2D congestion density with Gaussian smoothing.

    Args:
        positions: dict of cell_name → (x, y)
        grid_size_x, grid_size_y: grid dimensions
        sigma: Gaussian blur radius

    Returns:
        2D numpy array of density values [0, 1+]
    """
    grid = np.zeros((grid_size_x, grid_size_y))

    for x, y in positions.values():
        ix = max(0, min(grid_size_x - 1, int(x)))
        iy = max(0, min(grid_size_y - 1, int(y)))
        grid[ix, iy] += 1

    # Normalize per SLICE capacity (4 LUTs + 8 FFs per SLICE)
    grid /= 4.0

    # Gaussian smoothing
    from scipy.ndimage import gaussian_filter
    grid = gaussian_filter(grid, sigma=sigma)

    return grid


def find_hotspots(grid, threshold=0.85):
    """Find congestion hotspot coordinates."""
    hotspots = []
    for x in range(grid.shape[0]):
        for y in range(grid.shape[1]):
            if grid[x, y] > threshold:
                hotspots.append((x, y, grid[x, y]))
    return hotspots


# ---- Dynamic Area Adjustment (UTPlaceF, TODO-2) ----------------------------
# Inflates cell "mass" in congested regions, increasing Coulomb repulsion.
# This prevents routing hotspots around fixed macros (BRAMs, DSPs) by forcing
# Vivado to reserve routing tracks during FD placement.
#
# Equations (UTPlaceF TCAD2018):
#   If A_v * U_v * γ_v > a_v:  a_v = min(a_v * β+, A_v * U_v * γ_v)
#   If A_v * U_v * γ_v < a_v AND R_v < R_max:  a_v = max(a_v * β-, target)
#   Otherwise: keep current mass
#
# Parameters (from paper, tuned for XC7Z010 at 85%+ util):
DAA_BETA_PLUS  = 1.1   # max inflation per iteration
DAA_BETA_MINUS = 0.95  # max shrink per iteration
DAA_R_MAX      = 0.65  # routing congestion threshold for shrinking
DAA_L          = 5     # neighborhood radius in CLB slices


def compute_daa_mass(cell_name, positions, congestion_grid, current_mass,
                     base_area=1.0,
                     beta_plus=DAA_BETA_PLUS, beta_minus=DAA_BETA_MINUS,
                     r_max=DAA_R_MAX, l=DAA_L):
    """Compute Dynamic Area Adjustment mass for a cell.

    The mass controls how hard a cell pushes away from congestion hotspots.
    Heavier mass = stronger Coulomb repulsion = more spreading.

    Args:
        cell_name:       name of the cell
        positions:       dict of cell_name → [x, y]
        congestion_grid: 2D numpy array from compute_congestion_grid()
        current_mass:    current mass of this cell (starts at base_area=1.0)
        base_area:       nominal area of one cell (1.0 = one SLICE LUT)
        beta_plus/minus: max inflation/shrink rate per iteration
        r_max:           congestion threshold above which we do NOT shrink
        l:               neighborhood radius in CLB slices

    Returns:
        new_mass (float): updated cell mass
    """
    if cell_name not in positions:
        return current_mass

    cx, cy = positions[cell_name]
    gx = congestion_grid.shape[0]
    gy = congestion_grid.shape[1]

    # Clamp cell coords to grid before computing neighbourhood
    # (cells placed outside grid bounds use the nearest grid point)
    cx_g = max(0, min(gx - 1, int(cx)))
    cy_g = max(0, min(gy - 1, int(cy)))

    # --- local utilization U_v: fraction of cells in L×L neighbourhood ---
    x0 = max(0, cx_g - l)
    x1 = min(gx - 1, cx_g + l)
    y0 = max(0, cy_g - l)
    y1 = min(gy - 1, cy_g + l)
    region_area = max(1, (x1 - x0 + 1) * (y1 - y0 + 1))
    local_density = float(np.mean(congestion_grid[x0:x1+1, y0:y1+1]))

    # --- routing congestion R_v: local grid value (0..1+) ---
    ix = max(0, min(gx - 1, int(cx)))
    iy = max(0, min(gy - 1, int(cy)))
    r_v = float(congestion_grid[ix, iy])

    # --- congestion inflation γ_v ---
    gamma_v = 1.0 + max(0.0, r_v - r_max)

    # --- target area (UTPlaceF Eq.: A_target = A_base * U_v * γ_v) ---
    target = base_area * local_density * gamma_v

    if target > current_mass:
        new_mass = min(current_mass * beta_plus, target)
    elif r_v < r_max:
        new_mass = max(current_mass * beta_minus, target)
    else:
        new_mass = current_mass

    return max(base_area, new_mass)  # always at least nominal area


# ---- Edge weight computation ------------------------------------------------

def compute_edge_weight(slack, period=5.0, lambda_=20.0, alpha=1.0, beta=0.1,
                        shared_pins=1):
    """Compute timing-aware edge weight.

    W_ij = alpha * exp(-lambda * S_ij / T) + beta * C_ij
    """
    s = float(slack) if not np.isnan(slack) else period
    w = alpha * np.exp(-lambda_ * s / period) + beta * shared_pins
    return max(w, 0.01)


# ---- Force-directed simulation ---------------------------------------------

def force_directed_refinement(positions, edges, carry_chains, hotspots,
                              fixed_cells, iterations=200, damping=0.85,
                              repulsion_k=5.0, temperature=1.0, cooldown=0.97,
                              verbose=True):
    """Run force-directed placement refinement.

    Args:
        positions: dict of cell_name → [x, y] (mutable)
        edges: list of (src, dst, weight) tuples
        carry_chains: dict of chain_id → CarryChain
        hotspots: list of (x, y, intensity) tuples
        fixed_cells: set of cell names that cannot move
        iterations: max iterations
        damping: velocity damping factor
        repulsion_k: repulsion strength from hotspots
        temperature: initial temperature (scales displacement)
        cooldown: temperature decay per iteration

    Returns:
        positions dict (modified in place), energy history
    """
    # Build adjacency list
    adj = defaultdict(list)
    for src, dst, weight in edges:
        if src in positions and dst in positions:
            adj[src].append((dst, weight))
            adj[dst].append((src, weight))

    # Map carry chain cells to their chain
    cell_to_chain = {}
    for cid, chain in carry_chains.items():
        for name in chain.cell_names:
            cell_to_chain[name] = cid

    # Initialize velocities
    velocities = {name: np.array([0.0, 0.0]) for name in positions}

    # Fan-in LUTs must stay co-located with their CARRY4 — exclude from individual movement.
    all_fanin_locked = set()
    for chain in carry_chains.values():
        all_fanin_locked |= chain.fanin_cells

    movable = (set(positions.keys()) - fixed_cells
               - set(cell_to_chain.keys()) - all_fanin_locked)
    # Carry chain bases are movable (the chain moves as a unit)
    carry_bases = {chain.cell_names[0] for chain in carry_chains.values()}

    energy_history = []
    temp = temperature

    # DAA: initial mass for each movable cell (starts at 1.0, inflates with congestion)
    daa_mass = {cell: 1.0 for cell in movable}
    # Compute initial congestion grid for DAA
    congestion_grid = compute_congestion_grid(positions)

    for iteration in range(iterations):
        total_energy = 0.0
        max_displacement = 0.0

        # Update DAA masses every 10 iterations (avoid per-step recompute cost)
        if iteration % 10 == 0:
            congestion_grid = compute_congestion_grid(positions)
            for cell in movable:
                daa_mass[cell] = compute_daa_mass(
                    cell, positions, congestion_grid, daa_mass[cell])

        # --- compute forces on regular (non-carry) cells ---
        for cell in movable:
            pos = np.array(positions[cell], dtype=float)
            force = np.array([0.0, 0.0])
            cell_mass = daa_mass[cell]

            # Spring forces from connected cells
            for neighbor, weight in adj[cell]:
                if neighbor in positions:
                    npos = np.array(positions[neighbor], dtype=float)
                    delta = npos - pos
                    force += weight * delta
                    total_energy += 0.5 * weight * np.sum(delta**2)

            # GPlace3 clock region quadratic penalty (augmented Lagrangian):
            # Pulls cell toward its assigned clock region center to prevent
            # cross-region scattering. Γ_i^x = penalty * (x - center_x)
            region = get_clock_region(pos[0], pos[1])
            if region in CLOCK_REGION_CENTERS:
                cx, cy = CLOCK_REGION_CENTERS[region]
                force += CLOCK_REGION_PENALTY * np.array([cx - pos[0], cy - pos[1]])

            # Repulsion from congestion hotspots — scaled by DAA mass
            # (heavier cell = more congested region = pushes harder outward)
            for hx, hy, intensity in hotspots:
                hp = np.array([hx, hy], dtype=float)
                delta = pos - hp
                dist_sq = max(1.0, np.sum(delta**2))
                force -= repulsion_k * intensity * cell_mass * delta / (dist_sq * np.sqrt(dist_sq))

            # Update velocity with damping
            velocities[cell] = (velocities[cell] + force) * damping

            # Apply displacement scaled by temperature
            displacement = velocities[cell] * temp
            disp_mag = np.sqrt(np.sum(displacement**2))
            max_displacement = max(max_displacement, disp_mag)

            # Clamp displacement to prevent explosions
            if disp_mag > 5.0:
                displacement = displacement * (5.0 / disp_mag)

            new_pos = pos + displacement
            new_pos[0] = max(0, min(DEVICE_X_MAX, new_pos[0]))
            new_pos[1] = max(0, min(DEVICE_Y_MAX, new_pos[1]))

            positions[cell] = [float(new_pos[0]), float(new_pos[1])]

        # --- compute forces on carry chains (macro-nodes) ---
        for cid, chain in carry_chains.items():
            force = np.array([0.0, 0.0])
            chain_pos = np.array([chain.base_x, chain.base_y], dtype=float)

            # Sum forces on all cells in the chain
            for cell_name in chain.cell_names:
                for neighbor, weight in adj[cell_name]:
                    if neighbor in positions:
                        npos = np.array(positions[neighbor], dtype=float)
                        delta = npos - chain_pos
                        force += weight * delta / chain.mass

            # GPlace3 clock region penalty for carry chains
            region = get_clock_region(chain_pos[0], chain_pos[1])
            if region in CLOCK_REGION_CENTERS:
                cx, cy = CLOCK_REGION_CENTERS[region]
                force += CLOCK_REGION_PENALTY * np.array([cx - chain_pos[0], cy - chain_pos[1]])

            # Repulsion from hotspots
            for hx, hy, intensity in hotspots:
                hp = np.array([hx, hy], dtype=float)
                delta = chain_pos - hp
                dist_sq = max(1.0, np.sum(delta**2))
                force -= repulsion_k * intensity * delta / (dist_sq * np.sqrt(dist_sq) * chain.mass)

            # Move the entire chain
            displacement = force * damping * temp
            disp_mag = np.sqrt(np.sum(displacement**2))
            if disp_mag > 3.0:
                displacement = displacement * (3.0 / disp_mag)

            chain.move(displacement[0], displacement[1])

            # Update positions for all cells in chain
            for i, cell_name in enumerate(chain.cell_names):
                positions[cell_name] = [float(chain.base_x),
                                        float(chain.base_y + i)]

        # Cool down
        temp *= cooldown
        energy_history.append(total_energy)

        if verbose and (iteration % 20 == 0 or iteration == iterations - 1):
            print(f"  Iter {iteration:4d}: energy={total_energy:.1f}, "
                  f"max_disp={max_displacement:.3f}, temp={temp:.4f}")

        # Convergence check
        if max_displacement < 0.01 and iteration > 20:
            if verbose:
                print(f"  Converged at iteration {iteration}")
            break

    # -------------------------------------------------------------------------
    # 7-SERIES CARRY4 LEGALITY ENFORCEMENT
    # After FD simulation, snap all CARRY4 cells and their fan-in LUTs to
    # exact integer coordinates. Fan-in LUTs must occupy the same X as their
    # chain and the nearest CARRY4's Y (7-series: LUT must be in same SLICE).
    # -------------------------------------------------------------------------
    for cid, chain in carry_chains.items():
        bx = int(round(chain.base_x))
        by = int(round(chain.base_y))
        # Clamp: chain must not start such that any cell lands on HROW (Y=50)
        carry_ys = list(range(by, by + chain.length))
        if HROW_Y in carry_ys:
            # Shift entire chain above HROW
            by = HROW_Y + 1
        by = max(0, min(DEVICE_Y_MAX - chain.length + 1, by))

        for i, (cell_name, _, _) in enumerate(chain.cells):
            positions[cell_name] = [float(bx), float(by + i)]

        # Snap fan-in LUTs to the same X; Y = nearest CARRY4 Y in chain
        chain_ys = [by + i for i in range(chain.length)]
        for lut_name in chain.fanin_cells:
            if lut_name in positions:
                lut_y = positions[lut_name][1]
                nearest_y = min(chain_ys, key=lambda cy: abs(cy - lut_y))
                positions[lut_name] = [float(bx), float(nearest_y)]

    return positions, energy_history


# ---- Generate Tcl LOC constraints ------------------------------------------

def generate_placement_tcl(original_positions, new_positions, fixed_cells,
                           output_path, min_move_dist=2.0):
    """Generate Tcl LOC constraint commands for moved cells.

    Only generates constraints for cells that moved significantly.
    """
    lines = []
    lines.append('#============================================================================')
    lines.append('# File:     (auto-generated by force_directed_refine.py)')
    lines.append('# Author:   Nils_Achermann')
    lines.append(f'# Date:     2026-03-26')
    lines.append('#')
    lines.append('# Description:')
    lines.append('#   Auto-generated LOC constraints from force-directed placement.')
    lines.append('#   Apply before place_design to guide cell placement.')
    lines.append('#')
    lines.append('# Usage:')
    lines.append('#   source <this_file>')
    lines.append('#   place_design -directive Explore')
    lines.append('#============================================================================')
    lines.append('')

    move_count = 0
    for cell_name in new_positions:
        if cell_name in fixed_cells:
            continue
        if cell_name not in original_positions:
            continue

        ox, oy = original_positions[cell_name]
        nx, ny = new_positions[cell_name]

        dist = abs(nx - ox) + abs(ny - oy)
        if dist < min_move_dist:
            continue

        # Round to integer SLICE coordinates
        nx = max(0, min(DEVICE_X_MAX, int(round(nx))))
        ny = max(0, min(DEVICE_Y_MAX, int(round(ny))))

        site = f"SLICE_X{nx}Y{ny}"
        lines.append(f'catch {{ set_property LOC {site} [get_cells {{{cell_name}}}] }}')
        # Use IS_LOC_FIXED FALSE so Vivado can adjust slightly if needed
        lines.append(f'catch {{ set_property IS_LOC_FIXED FALSE [get_cells {{{cell_name}}}] }}')
        move_count += 1

    lines.append('')
    lines.append(f'puts "INFO \\[fd_apply_placement\\] Applied {move_count} LOC constraints."')

    with open(output_path, 'w') as f:
        f.write('\n'.join(lines) + '\n')

    return move_count


# ---- Visualization ---------------------------------------------------------

def plot_before_after(orig_pos, new_pos, carry_chains, hotspots, output_path):
    """Save before/after placement scatter plot."""
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt

        fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(16, 8))

        # Before
        ox = [p[0] for p in orig_pos.values()]
        oy = [p[1] for p in orig_pos.values()]
        ax1.scatter(ox, oy, s=1, alpha=0.3, c='steelblue')
        ax1.set_title('Before Force-Directed Refinement')
        ax1.set_xlabel('X (SLICE column)')
        ax1.set_ylabel('Y (SLICE row)')
        ax1.set_xlim(-1, DEVICE_X_MAX + 1)
        ax1.set_ylim(-1, DEVICE_Y_MAX + 1)
        ax1.axhline(y=HROW_Y, color='red', linestyle='--', alpha=0.5, label='HROW')
        ax1.legend()
        ax1.grid(True, alpha=0.2)

        # After
        nx = [p[0] for p in new_pos.values()]
        ny = [p[1] for p in new_pos.values()]
        ax2.scatter(nx, ny, s=1, alpha=0.3, c='forestgreen')

        # Highlight hotspots
        if hotspots:
            hx = [h[0] for h in hotspots]
            hy = [h[1] for h in hotspots]
            ax2.scatter(hx, hy, s=30, c='red', marker='x', alpha=0.5, label='Hotspots')

        # Highlight carry chains
        for chain in carry_chains.values():
            positions = chain.get_positions()
            cx = [p[0] for p in positions]
            cy = [p[1] for p in positions]
            ax2.plot(cx, cy, 'orange', linewidth=2, alpha=0.6)

        ax2.set_title('After Force-Directed Refinement')
        ax2.set_xlabel('X (SLICE column)')
        ax2.set_ylabel('Y (SLICE row)')
        ax2.set_xlim(-1, DEVICE_X_MAX + 1)
        ax2.set_ylim(-1, DEVICE_Y_MAX + 1)
        ax2.axhline(y=HROW_Y, color='red', linestyle='--', alpha=0.5, label='HROW')
        ax2.legend()
        ax2.grid(True, alpha=0.2)

        fig.tight_layout()
        fig.savefig(output_path, dpi=150)
        plt.close(fig)
        print(f"  Plot saved: {output_path}")
    except ImportError:
        print("  (matplotlib not available — skipping plot)")


# ---- Main ------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(
        description='Force-directed placement refinement (CARRY4-aware)'
    )
    p.add_argument('--graph', default='/tmp/vtopt_netlist_graph.csv',
                   help='Netlist graph CSV')
    p.add_argument('--placement', default='/tmp/vtopt_placement.csv',
                   help='Current placement CSV (from fd_export_placement.tcl)')
    p.add_argument('--out-tcl', default='/tmp/vtopt_fd_placement.tcl',
                   help='Output Tcl LOC constraint file')
    p.add_argument('--out-plot', default='/tmp/vtopt_fd_before_after.png',
                   help='Output before/after scatter plot')
    p.add_argument('--iterations', type=int, default=200,
                   help='Max simulation iterations (default: 200)')
    p.add_argument('--damping', type=float, default=0.85,
                   help='Velocity damping factor (default: 0.85)')
    p.add_argument('--repulsion', type=float, default=5.0,
                   help='Congestion repulsion strength (default: 5.0)')
    p.add_argument('--temperature', type=float, default=1.0,
                   help='Initial temperature (default: 1.0)')
    p.add_argument('--cooldown', type=float, default=0.97,
                   help='Temperature decay per iteration (default: 0.97)')
    p.add_argument('--congestion-threshold', type=float, default=0.85,
                   help='Density threshold for hotspot (default: 0.85)')
    p.add_argument('--min-move', type=float, default=2.0,
                   help='Min Manhattan distance to generate LOC (default: 2.0)')
    p.add_argument('--lambda', type=float, default=20.0, dest='lambda_',
                   help='Edge weight sharpness (default: 20.0)')
    p.add_argument('--period', type=float, default=5.0,
                   help='Clock period in ns (default: 5.0)')
    args = p.parse_args()

    # ---- load data ----------------------------------------------------------
    graph_path = Path(args.graph)
    place_path = Path(args.placement)

    if not graph_path.exists():
        print(f"Netlist graph not found: {args.graph}")
        sys.exit(1)
    if not place_path.exists():
        print(f"Placement data not found: {args.placement}")
        sys.exit(1)

    print(f"\n=== Force-Directed Placement Refinement ===")

    graph_df = pd.read_csv(args.graph)
    place_df = pd.read_csv(args.placement)
    print(f"Graph edges: {len(graph_df)}")
    print(f"Placed cells: {len(place_df)}")

    # ---- build position map -------------------------------------------------
    positions = {}
    fixed_cells = set()
    carry_chain_cells = defaultdict(list)

    for _, row in place_df.iterrows():
        name = row['cell_name']
        x = float(row['x'])
        y = float(row['y'])
        if x < 0 or y < 0:
            continue

        positions[name] = [x, y]

        if int(row.get('is_fixed', 0)) == 1:
            fixed_cells.add(name)

        if int(row.get('is_carry', 0)) == 1:
            cc_id = int(row['carry_chain_id'])
            carry_chain_cells[cc_id].append((name, x, y))

    # Save original positions for comparison
    original_positions = {k: list(v) for k, v in positions.items()}

    print(f"Movable cells: {len(positions) - len(fixed_cells)}")
    print(f"Fixed cells: {len(fixed_cells)}")

    # ---- build carry chains -------------------------------------------------
    carry_chains = {}
    for cc_id, cells in carry_chain_cells.items():
        if len(cells) > 0:
            carry_chains[cc_id] = CarryChain(cc_id, cells)

    print(f"CARRY4 chains: {len(carry_chains)}")

    # ---- build edges --------------------------------------------------------
    edges = []
    for _, row in graph_df.iterrows():
        src = row['src_cell']
        dst = row['sink_cell']
        slack = float(row.get('slack_ns', args.period))

        weight = compute_edge_weight(
            slack, period=args.period, lambda_=args.lambda_
        )
        edges.append((src, dst, weight))

    print(f"Weighted edges: {len(edges)}")

    # ---- compute congestion and find hotspots --------------------------------
    try:
        grid = compute_congestion_grid(positions)
        hotspots = find_hotspots(grid, threshold=args.congestion_threshold)
        print(f"Congestion hotspots: {len(hotspots)}")
    except ImportError:
        print("  (scipy not available — skipping congestion model)")
        hotspots = []

    # ---- run simulation -----------------------------------------------------
    print(f"\nRunning simulation ({args.iterations} max iterations)...")
    positions, energy = force_directed_refinement(
        positions, edges, carry_chains, hotspots, fixed_cells,
        iterations=args.iterations,
        damping=args.damping,
        repulsion_k=args.repulsion,
        temperature=args.temperature,
        cooldown=args.cooldown,
    )

    # ---- verify CARRY4 constraints ------------------------------------------
    violations = 0
    for cid, chain in carry_chains.items():
        positions_list = chain.get_positions()
        for i, (x, y) in enumerate(positions_list):
            if i > 0 and x != positions_list[0][0]:
                violations += 1
            if y < 0 or y > DEVICE_Y_MAX:
                violations += 1
        # Check HROW crossing
        y_min = positions_list[0][1]
        y_max = positions_list[-1][1]
        if y_min < HROW_Y <= y_max:
            violations += 1

    if violations > 0:
        print(f"\nWARNING: {violations} CARRY4 constraint violations detected!")
    else:
        print(f"\nCARRY4 constraints: OK (no HROW crossings, columns aligned)")

    # ---- generate output ----------------------------------------------------
    move_count = generate_placement_tcl(
        original_positions, positions, fixed_cells,
        args.out_tcl, min_move_dist=args.min_move
    )
    print(f"LOC constraints generated: {move_count}")
    print(f"Tcl file: {args.out_tcl}")

    # ---- plot ---------------------------------------------------------------
    plot_before_after(original_positions, positions, carry_chains,
                      hotspots, args.out_plot)

    # ---- summary ------------------------------------------------------------
    total_displacement = 0.0
    move_cells = 0
    for name in positions:
        if name in fixed_cells or name not in original_positions:
            continue
        ox, oy = original_positions[name]
        nx, ny = positions[name]
        d = abs(nx - ox) + abs(ny - oy)
        if d >= args.min_move:
            total_displacement += d
            move_cells += 1

    print(f"\n=== Summary ===")
    print(f"  Cells moved (>= {args.min_move} SLICEs): {move_cells}")
    print(f"  Total displacement: {total_displacement:.0f} SLICE units")
    print(f"  CARRY4 violations: {violations}")
    if len(energy) > 1:
        print(f"  Energy: {energy[0]:.1f} → {energy[-1]:.1f} "
              f"({(1 - energy[-1]/max(energy[0], 1))*100:.1f}% reduction)")
    print(f"\n  Next steps:")
    print(f"  1. source {args.out_tcl}  (in Vivado, before place_design)")
    print(f"  2. place_design -directive Explore")
    print(f"  3. route_design")
    print(f"  4. report_timing_summary")


if __name__ == '__main__':
    main()
