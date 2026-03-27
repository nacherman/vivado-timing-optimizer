#!/usr/bin/env python3
#============================================================================
# File:     src/graph_analyzer.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Builds a weighted connectivity graph from a Vivado netlist CSV export
#   and performs multi-level analysis for timing-driven placement optimization.
#
#   Analysis stages:
#   1. Graph construction with timing-weighted edges
#   2. CARRY4 chain detection (rigid spines)
#   3. Two-tier clustering:
#      - Tier 1: Spectral bisection → 4 clock region partitions
#      - Tier 2: Louvain community detection → micro-clusters
#   4. Fanout analysis → cell replication candidates
#   5. Congestion density heat map
#   6. Criticality map → timing anchor identification
#
#   Outputs:
#   - JSON analysis report
#   - Tcl constraint script (pblocks, micro-pblocks)
#   - Cell replication candidate list
#
# Usage:
#   python3 tools/graph_analyzer.py --csv /tmp/vtopt_netlist_graph.csv
#   python3 tools/graph_analyzer.py --csv graph.csv --clock-period 5.0
#============================================================================

import argparse
import csv
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

import networkx as nx
import numpy as np


# ---- Edge weight formula (from NotebookLM brainstorming) -------------------
# W_ij = α * exp(-λ * S_ij / T) + β * C_ij
# λ = 20.0 (per NotebookLM review: 5.0 is too weak)
LAMBDA = 20.0
ALPHA = 1.0
BETA = 0.5


def compute_edge_weight(slack_ns: float, shared_pins: int,
                        clock_period: float) -> float:
    """Compute edge weight combining timing criticality and connectivity."""
    timing_weight = ALPHA * math.exp(-LAMBDA * (slack_ns / clock_period))
    connectivity_weight = BETA * shared_pins
    return timing_weight + connectivity_weight


# ---- Graph construction ----------------------------------------------------
def build_graph(csv_path: str, clock_period: float) -> nx.DiGraph:
    """Build a directed graph from the netlist CSV export."""
    G = nx.DiGraph()
    edge_slacks = defaultdict(list)    # (src, sink) -> [slack values]
    edge_pins = defaultdict(int)       # (src, sink) -> shared pin count

    with open(csv_path) as f:
        reader = csv.DictReader(f)
        for row in reader:
            src = row['src_cell']
            sink = row['sink_cell']
            if src == sink:
                continue

            # Add nodes with attributes
            if src not in G:
                G.add_node(src,
                           cell_type=row['src_type'],
                           hier=row['src_hier'],
                           x=int(row['src_x']),
                           y=int(row['src_y']),
                           is_carry=int(row.get('is_carry', 0)),
                           clock=row.get('clock_domain', 'unknown'))
            if sink not in G:
                G.add_node(sink,
                           cell_type=row['sink_type'],
                           hier=row['sink_hier'],
                           x=int(row['sink_x']),
                           y=int(row['sink_y']),
                           is_carry=0,
                           clock=row.get('clock_domain', 'unknown'))

            slack = float(row['slack_ns'])
            edge_slacks[(src, sink)].append(slack)
            edge_pins[(src, sink)] += 1

    # Pre-compute fanout per source node (number of distinct sinks)
    src_fanout = defaultdict(int)
    for (src, _sink) in edge_slacks:
        src_fanout[src] += 1

    # Add edges with computed weights
    for (src, sink), slacks in edge_slacks.items():
        worst_slack = min(slacks)
        pins = edge_pins[(src, sink)]
        weight = compute_edge_weight(worst_slack, pins, clock_period)
        fanout = max(1, src_fanout[src])

        G.add_edge(src, sink,
                   weight=weight,
                   slack=worst_slack,
                   shared_pins=pins,
                   fanout=fanout)

    return G


# ---- CARRY4 chain detection ------------------------------------------------
def detect_carry_chains(G: nx.DiGraph) -> list:
    """Find CARRY4 chains — cells connected in vertical columns."""
    carry_cells = [n for n, d in G.nodes(data=True)
                   if 'CARRY' in d.get('cell_type', '')]

    if not carry_cells:
        return []

    # Group carries by X coordinate (they must be in same column)
    x_groups = defaultdict(list)
    for c in carry_cells:
        x = G.nodes[c].get('x', -1)
        if x >= 0:
            x_groups[x].append(c)

    chains = []
    for x, cells in x_groups.items():
        # Sort by Y coordinate
        cells_sorted = sorted(cells, key=lambda c: G.nodes[c].get('y', 0))

        # Find contiguous runs
        chain = [cells_sorted[0]]
        for i in range(1, len(cells_sorted)):
            y_prev = G.nodes[cells_sorted[i-1]].get('y', 0)
            y_curr = G.nodes[cells_sorted[i]].get('y', 0)
            if y_curr - y_prev <= 1:  # contiguous
                chain.append(cells_sorted[i])
            else:
                if len(chain) >= 2:
                    chains.append(list(chain))
                chain = [cells_sorted[i]]
        if len(chain) >= 2:
            chains.append(list(chain))

    return chains


# ---- Two-tier clustering ---------------------------------------------------
def spectral_partition(G: nx.DiGraph, k: int = 4) -> dict:
    """Tier 1: Spectral bisection into k partitions for clock regions."""
    if len(G) < k:
        return {n: 0 for n in G.nodes()}

    # Convert to undirected for spectral analysis
    U = G.to_undirected()

    # Use NetworkX spectral ordering as basis for partitioning
    try:
        # Compute Fiedler vector (2nd smallest eigenvalue of Laplacian)
        L = nx.laplacian_matrix(U, weight='weight').toarray().astype(float)
        eigenvalues, eigenvectors = np.linalg.eigh(L)

        # Use 2nd and 3rd eigenvectors for 4-way partitioning
        if len(eigenvalues) >= 3:
            v2 = eigenvectors[:, 1]
            v3 = eigenvectors[:, 2]
        else:
            v2 = eigenvectors[:, min(1, len(eigenvalues)-1)]
            v3 = np.zeros(len(G))

        nodes = list(U.nodes())
        partition = {}

        for i, node in enumerate(nodes):
            # 4-way partition based on signs of v2 and v3
            if v2[i] >= 0 and v3[i] >= 0:
                partition[node] = 0  # X0Y0
            elif v2[i] < 0 and v3[i] >= 0:
                partition[node] = 1  # X1Y0
            elif v2[i] >= 0 and v3[i] < 0:
                partition[node] = 2  # X0Y1
            else:
                partition[node] = 3  # X1Y1

        return partition

    except Exception:
        # Fallback: partition by hierarchy prefix
        hier_groups = defaultdict(list)
        for n in G.nodes():
            hier = G.nodes[n].get('hier', '')
            hier_groups[hier].append(n)

        partition = {}
        for i, (_, cells) in enumerate(hier_groups.items()):
            region = i % k
            for c in cells:
                partition[c] = region
        return partition


def louvain_micro_clusters(G: nx.DiGraph, partition: dict) -> dict:
    """Tier 2: Louvain community detection within each spectral partition."""
    micro_clusters = {}
    cluster_id = 0

    for region in range(max(partition.values()) + 1):
        region_nodes = [n for n, p in partition.items() if p == region]
        if len(region_nodes) < 2:
            for n in region_nodes:
                micro_clusters[n] = cluster_id
            cluster_id += 1
            continue

        # Create subgraph for this region
        subG = G.subgraph(region_nodes).to_undirected()

        try:
            communities = nx.community.louvain_communities(
                subG, weight='weight', resolution=1.0, seed=42)

            for community in communities:
                for n in community:
                    micro_clusters[n] = cluster_id
                cluster_id += 1

        except Exception:
            # Fallback: each node is its own cluster
            for n in region_nodes:
                micro_clusters[n] = cluster_id
                cluster_id += 1

    return micro_clusters


# ---- Fanout analysis -------------------------------------------------------
def find_replication_candidates(G: nx.DiGraph, partition: dict,
                                fanout_threshold: int = 16) -> list:
    """Find high-fanout cells whose sinks span 2+ clock regions."""
    candidates = []

    for node in G.nodes():
        successors = list(G.successors(node))
        if len(successors) < fanout_threshold:
            continue

        # Check how many regions the sinks span
        sink_regions = set()
        for s in successors:
            if s in partition:
                sink_regions.add(partition[s])

        if len(sink_regions) >= 2:
            candidates.append({
                'cell': node,
                'cell_type': G.nodes[node].get('cell_type', ''),
                'fanout': len(successors),
                'regions': sorted(sink_regions),
                'num_regions': len(sink_regions),
            })

    # Sort by fanout (highest first)
    candidates.sort(key=lambda c: c['fanout'], reverse=True)
    return candidates


# ---- Congestion density ----------------------------------------------------
def compute_congestion_density(G: nx.DiGraph,
                                grid_x: int = 30,
                                grid_y: int = 100) -> np.ndarray:
    """Compute cell density per tile as a 2D grid."""
    density = np.zeros((grid_x, grid_y))

    for node, data in G.nodes(data=True):
        x = data.get('x', -1)
        y = data.get('y', -1)
        if 0 <= x < grid_x and 0 <= y < grid_y:
            density[x, y] += 0.25  # each cell ≈ 1/4 of a SLICE

    # Gaussian smoothing (simple 3x3 kernel)
    kernel = np.array([[0.0625, 0.125, 0.0625],
                       [0.125,  0.25,  0.125],
                       [0.0625, 0.125, 0.0625]])

    smoothed = np.zeros_like(density)
    for x in range(1, grid_x - 1):
        for y in range(1, grid_y - 1):
            smoothed[x, y] = np.sum(density[x-1:x+2, y-1:y+2] * kernel)

    return smoothed


def find_hotspots(density: np.ndarray, threshold: float = 0.85) -> list:
    """Find congestion hotspots where density exceeds threshold."""
    hotspots = []
    for x in range(density.shape[0]):
        for y in range(density.shape[1]):
            if density[x, y] > threshold:
                hotspots.append({'x': int(x), 'y': int(y),
                                'density': float(density[x, y])})
    return hotspots


# ---- Criticality map -------------------------------------------------------
def find_timing_anchors(G: nx.DiGraph, top_n: int = 20) -> list:
    """Find cells that appear on the most critical paths (timing anchors)."""
    # Count how many critical edges (negative slack) each node participates in
    critical_count = Counter()
    total_negative_slack = defaultdict(float)

    for u, v, data in G.edges(data=True):
        slack = data.get('slack', 999.0)
        if slack < 0:
            critical_count[u] += 1
            critical_count[v] += 1
            total_negative_slack[u] += abs(slack)
            total_negative_slack[v] += abs(slack)

    anchors = []
    for node, count in critical_count.most_common(top_n):
        anchors.append({
            'cell': node,
            'cell_type': G.nodes[node].get('cell_type', ''),
            'critical_edge_count': count,
            'total_negative_slack': round(total_negative_slack[node], 3),
            'x': G.nodes[node].get('x', -1),
            'y': G.nodes[node].get('y', -1),
        })

    return anchors


# ---- Tcl constraint generation ---------------------------------------------
REGION_MAP = {0: 'X0Y0', 1: 'X1Y0', 2: 'X0Y1', 3: 'X1Y1'}


def generate_tcl_constraints(partition: dict, micro_clusters: dict,
                              carry_chains: list,
                              output_path: str) -> None:
    """Generate Tcl script with pblock constraints from graph analysis."""
    with open(output_path, 'w') as f:
        f.write("#============================================================================\n")
        f.write("# Auto-generated by graph_analyzer.py\n")
        f.write("# Timing-driven placement constraints from netlist graph analysis\n")
        f.write("#============================================================================\n\n")

        # Mark CARRY4 chains as immovable groups
        f.write("# ---- CARRY4 chains (do not split across regions) ----\n")
        for i, chain in enumerate(carry_chains):
            f.write(f"# CARRY chain {i}: {len(chain)} cells\n")

        # Micro-cluster pblocks (soft constraints)
        cluster_cells = defaultdict(list)
        for cell, cid in micro_clusters.items():
            cluster_cells[cid].append(cell)

        f.write("\n# ---- Micro-cluster pblocks (IS_SOFT TRUE) ----\n")
        f.write("# Generated from Louvain community detection\n")
        f.write("# These guide the placer but allow overflow if needed\n\n")

        for cid, cells in sorted(cluster_cells.items()):
            if len(cells) < 4:  # skip tiny clusters
                continue

            # Determine which region this cluster belongs to
            region_votes = Counter()
            for c in cells:
                if c in partition:
                    region_votes[partition[c]] += 1
            if region_votes:
                dominant_region = region_votes.most_common(1)[0][0]
            else:
                dominant_region = 0

            region_name = REGION_MAP.get(dominant_region, 'X0Y0')

            f.write(f"# Cluster {cid}: {len(cells)} cells → CLOCKREGION_{region_name}\n")
            # Only write pblock for clusters with 10+ cells to avoid over-constraining
            if len(cells) >= 10:
                pb_name = f"pb_cluster_{cid}"
                f.write(f"if {{[llength [get_pblocks {pb_name} -quiet]] > 0}} {{\n")
                f.write(f"    delete_pblock [get_pblocks {pb_name}]\n")
                f.write(f"}}\n")
                f.write(f"create_pblock {pb_name}\n")

                # Add cells (use catch in case some don't exist post-opt)
                cell_list = ' '.join(cells[:50])  # limit to avoid too-long Tcl lines
                f.write(f"catch {{add_cells_to_pblock [get_pblocks {pb_name}] "
                        f"[get_cells -quiet {{{cell_list}}}]}}\n")
                f.write(f"resize_pblock [get_pblocks {pb_name}] "
                        f"-add {{CLOCKREGION_{region_name}}}\n")
                f.write(f"set_property IS_SOFT TRUE [get_pblocks {pb_name}]\n\n")

        f.write("puts \"INFO [graph_constraints] Graph-derived constraints applied.\"\n")


# ---- Main ------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(
        description='Netlist graph analyzer for timing-driven placement')
    p.add_argument('--csv', required=True,
                   help='Path to netlist CSV from netlist_graph_export.tcl')
    p.add_argument('--clock-period', type=float, default=5.0,
                   help='Clock period in ns (default: 5.0)')
    p.add_argument('--out-json', default='/tmp/vtopt_graph_analysis.json',
                   help='Output JSON report')
    p.add_argument('--out-tcl', default='/tmp/vtopt_graph_constraints.tcl',
                   help='Output Tcl constraint script')
    p.add_argument('--fanout-threshold', type=int, default=16,
                   help='Minimum fanout for replication candidates')
    args = p.parse_args()

    if not Path(args.csv).exists():
        print(f"Error: CSV file not found: {args.csv}", file=sys.stderr)
        sys.exit(1)

    print(f"Loading graph from {args.csv}...")
    G = build_graph(args.csv, args.clock_period)
    print(f"  Nodes: {G.number_of_nodes()}")
    print(f"  Edges: {G.number_of_edges()}")

    # Detect CARRY4 chains
    print("Detecting CARRY4 chains...")
    carry_chains = detect_carry_chains(G)
    print(f"  Found {len(carry_chains)} chains "
          f"({sum(len(c) for c in carry_chains)} cells)")

    # Tier 1: Spectral partition
    print("Running spectral bisection (Tier 1)...")
    partition = spectral_partition(G, k=4)
    region_counts = Counter(partition.values())
    for r, c in sorted(region_counts.items()):
        print(f"  Region {REGION_MAP.get(r, r)}: {c} cells")

    # Tier 2: Louvain micro-clustering
    print("Running Louvain community detection (Tier 2)...")
    micro_clusters = louvain_micro_clusters(G, partition)
    n_clusters = len(set(micro_clusters.values()))
    print(f"  Found {n_clusters} micro-clusters")

    # Fanout analysis
    print("Analyzing fanout for replication candidates...")
    replication_candidates = find_replication_candidates(
        G, partition, args.fanout_threshold)
    print(f"  Found {len(replication_candidates)} replication candidates")

    # Congestion density
    print("Computing congestion density...")
    density = compute_congestion_density(G)
    hotspots = find_hotspots(density)
    print(f"  Found {len(hotspots)} congestion hotspots")

    # Timing anchors
    print("Finding timing anchors...")
    anchors = find_timing_anchors(G)
    if anchors:
        print(f"  Top anchor: {anchors[0]['cell']} "
              f"({anchors[0]['critical_edge_count']} critical edges)")

    # ---- Generate outputs ---------------------------------------------------
    # JSON report
    report = {
        'graph': {
            'nodes': G.number_of_nodes(),
            'edges': G.number_of_edges(),
            'clock_period_ns': args.clock_period,
        },
        'carry_chains': [
            {'cells': chain, 'length': len(chain)}
            for chain in carry_chains
        ],
        'partition': {
            REGION_MAP.get(r, str(r)): count
            for r, count in sorted(region_counts.items())
        },
        'micro_clusters': n_clusters,
        'replication_candidates': replication_candidates[:20],
        'hotspots': hotspots[:20],
        'timing_anchors': anchors[:20],
        'edge_weight_params': {
            'lambda': LAMBDA,
            'alpha': ALPHA,
            'beta': BETA,
        },
    }

    with open(args.out_json, 'w') as f:
        json.dump(report, f, indent=2)
    print(f"\nJSON report: {args.out_json}")

    # Tcl constraints
    generate_tcl_constraints(partition, micro_clusters, carry_chains,
                             args.out_tcl)
    print(f"Tcl constraints: {args.out_tcl}")

    # Summary
    print("\n=== Graph Analysis Summary ===")
    print(f"  Cells: {G.number_of_nodes()}")
    print(f"  Nets:  {G.number_of_edges()}")
    print(f"  CARRY4 chains: {len(carry_chains)}")
    print(f"  Spectral partitions: {len(region_counts)}")
    print(f"  Louvain micro-clusters: {n_clusters}")
    print(f"  Replication candidates: {len(replication_candidates)}")
    print(f"  Congestion hotspots: {len(hotspots)}")
    print(f"  Timing anchors: {len(anchors)}")

    # Print critical warnings
    n_negative = sum(1 for u, v, d in G.edges(data=True)
                     if d.get('slack', 999) < 0)
    if n_negative > 0:
        print(f"\n  WARNING: {n_negative} edges with negative slack")

    return 0


if __name__ == '__main__':
    sys.exit(main())
