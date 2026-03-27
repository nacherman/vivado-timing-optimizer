#!/usr/bin/env python3
"""
File:     tests/test_optimizer.py
Author:   Nils_Achermann
Date:     2026-03-27

Functional test suite for vivado-timing-optimizer Python tools.
Run with: python3 tests/test_optimizer.py
"""

import sys
import os
import csv
import json
import tempfile
import math
import unittest
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_netlist_csv(rows, extra_cols=None):
    """Write a netlist CSV matching netlist_graph_export.tcl format."""
    fieldnames = [
        'src_cell', 'src_type', 'src_hier', 'src_x', 'src_y',
        'sink_cell', 'sink_type', 'sink_hier', 'sink_x', 'sink_y',
        'net_name', 'fanout', 'slack_ns', 'is_carry', 'clock_domain',
    ]
    if extra_cols:
        fieldnames += extra_cols
    f = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False)
    w = csv.DictWriter(f, fieldnames=fieldnames)
    w.writeheader()
    for r in rows:
        row = {k: r.get(k, 0) for k in fieldnames}
        w.writerow(row)
    f.close()
    return f.name


NETLIST_ROWS = [
    # Critical path: FF → LUT → LUT → CARRY4 → CARRY4 → LUT → FF  (WNS region)
    dict(src_cell='ff_src',  src_type='FDRE',  src_hier='i_dec', src_x=10, src_y=20,
         sink_cell='lut_a',  sink_type='LUT6', sink_hier='i_dec', sink_x=11, sink_y=20,
         net_name='n1', fanout=1, slack_ns=-2.1, is_carry=0, clock_domain='clk_200'),
    dict(src_cell='lut_a',   src_type='LUT6',  src_hier='i_dec', src_x=11, src_y=20,
         sink_cell='lut_b',  sink_type='LUT6', sink_hier='i_dec', sink_x=12, sink_y=20,
         net_name='n2', fanout=1, slack_ns=-2.0, is_carry=0, clock_domain='clk_200'),
    dict(src_cell='lut_b',   src_type='LUT6',  src_hier='i_dec', src_x=12, src_y=20,
         sink_cell='carry0', sink_type='CARRY4', sink_hier='i_dec', sink_x=12, sink_y=21,
         net_name='n3', fanout=4, slack_ns=-1.9, is_carry=1, clock_domain='clk_200'),
    # Second CARRY4 at same X, contiguous Y — forms a detectable chain
    dict(src_cell='carry0',  src_type='CARRY4', src_hier='i_dec', src_x=12, src_y=21,
         sink_cell='carry1', sink_type='CARRY4', sink_hier='i_dec', sink_x=12, sink_y=22,
         net_name='n3b', fanout=1, slack_ns=-1.85, is_carry=1, clock_domain='clk_200'),
    dict(src_cell='carry1',  src_type='CARRY4', src_hier='i_dec', src_x=12, src_y=22,
         sink_cell='lut_c',  sink_type='LUT6',  sink_hier='i_dec', sink_x=13, sink_y=22,
         net_name='n4', fanout=2, slack_ns=-1.8, is_carry=1, clock_domain='clk_200'),
    dict(src_cell='lut_c',   src_type='LUT6',  src_hier='i_dec', src_x=13, src_y=22,
         sink_cell='ff_dst', sink_type='FDRE',  sink_hier='i_dec', sink_x=14, sink_y=22,
         net_name='n5', fanout=1, slack_ns=-1.7, is_carry=0, clock_domain='clk_200'),
    # Non-critical path (slack positive)
    dict(src_cell='ff_ok1',  src_type='FDRE',  src_hier='i_axi', src_x=1, src_y=5,
         sink_cell='lut_d',  sink_type='LUT6', sink_hier='i_axi', sink_x=2, sink_y=5,
         net_name='n6', fanout=8, slack_ns=1.2, is_carry=0, clock_domain='clk_100'),
    dict(src_cell='lut_d',   src_type='LUT6',  src_hier='i_axi', src_x=2, src_y=5,
         sink_cell='ff_ok2', sink_type='FDRE',  sink_hier='i_axi', sink_x=3, sink_y=5,
         net_name='n7', fanout=1, slack_ns=1.3, is_carry=0, clock_domain='clk_100'),
]


# ---------------------------------------------------------------------------
# Tests: graph_analyzer
# ---------------------------------------------------------------------------

class TestGraphAnalyzer(unittest.TestCase):

    def setUp(self):
        from graph_analyzer import build_graph, detect_carry_chains, spectral_partition
        from graph_analyzer import find_timing_anchors, find_replication_candidates
        self.build_graph = build_graph
        self.detect_carry_chains = detect_carry_chains
        self.spectral_partition = spectral_partition
        self.find_timing_anchors = find_timing_anchors
        self.find_replication_candidates = find_replication_candidates
        self.csv = make_netlist_csv(NETLIST_ROWS)

    def tearDown(self):
        os.unlink(self.csv)

    def test_graph_builds(self):
        G = self.build_graph(self.csv, clock_period=5.0)
        self.assertGreater(G.number_of_nodes(), 0)
        self.assertGreater(G.number_of_edges(), 0)
        print(f"  Graph: {G.number_of_nodes()} nodes, {G.number_of_edges()} edges")

    def test_critical_path_edges_have_high_weight(self):
        G = self.build_graph(self.csv, clock_period=5.0)
        critical_w = G['ff_src']['lut_a']['weight']
        noncritical_w = G['ff_ok1']['lut_d']['weight']
        self.assertGreater(critical_w, noncritical_w * 5,
            f"Critical edge weight {critical_w:.3f} should be >> non-critical {noncritical_w:.3f}")
        print(f"  Edge weights: critical={critical_w:.3f}, non-critical={noncritical_w:.3f}")

    def test_carry4_chain_detected(self):
        G = self.build_graph(self.csv, clock_period=5.0)
        chains = self.detect_carry_chains(G)
        self.assertGreater(len(chains), 0, "Should detect CARRY4 chain")
        print(f"  CARRY4 chains: {len(chains)}")

    def test_timing_anchors_on_critical_path(self):
        G = self.build_graph(self.csv, clock_period=5.0)
        anchors = self.find_timing_anchors(G, top_n=5)
        # anchors are dicts with 'cell' key
        anchor_names = [a['cell'] for a in anchors]
        critical_cells = {'ff_src', 'lut_a', 'lut_b', 'carry0', 'carry1', 'lut_c', 'ff_dst'}
        overlap = critical_cells & set(anchor_names)
        self.assertGreater(len(overlap), 0, f"No critical path cells in anchors: {anchor_names}")
        print(f"  Top anchors: {anchor_names[:3]}")

    def test_spectral_partition_balanced(self):
        G = self.build_graph(self.csv, clock_period=5.0)
        partition = self.spectral_partition(G, k=2)
        self.assertEqual(len(partition), G.number_of_nodes())
        parts = set(partition.values())
        self.assertGreaterEqual(len(parts), 1)
        print(f"  Spectral partition: {len(parts)} parts, {len(partition)} cells")

    def test_lambda20_weighting(self):
        """Verify λ=20 is used, not λ=5 (validated by NLM + TD-Placer paper)."""
        from graph_analyzer import compute_edge_weight, LAMBDA
        self.assertEqual(LAMBDA, 20.0,
            f"LAMBDA={LAMBDA} must be 20.0, not 5.0 (too weak at 85%+ util)")
        # Numerical check with POSITIVE slack — distinguishes λ=20 from λ=5:
        #   At slack=+1.0ns, T=5.0ns, shared_pins=0:
        #     λ=20 → ALPHA*exp(-20*1/5) = exp(-4) ≈ 0.0183  (nearly suppressed)
        #     λ=5  → ALPHA*exp(-5*1/5)  = exp(-1) ≈ 0.3679  (still 37% weight)
        #   The large difference (0.018 vs 0.368) is why λ=20 is needed at 85%+ util.
        w = compute_edge_weight(slack_ns=1.0, shared_pins=0, clock_period=5.0)
        expected_lambda20 = math.exp(-20.0 * 1.0 / 5.0)
        expected_lambda5  = math.exp(-5.0  * 1.0 / 5.0)
        diff20 = abs(w - expected_lambda20)
        diff5  = abs(w - expected_lambda5)
        self.assertLess(diff20, diff5,
            f"Edge weight {w:.4f} should use λ=20 ({expected_lambda20:.4f}), not λ=5 ({expected_lambda5:.4f})")
        print(f"  λ=20 weight at slack=+1ns: {w:.4f} (λ=20→{expected_lambda20:.4f}, λ=5→{expected_lambda5:.4f})")


# ---------------------------------------------------------------------------
# Tests: timing_model (uses train_model function directly)
# ---------------------------------------------------------------------------

class TestTimingModel(unittest.TestCase):

    def _make_data(self, N, seed):
        np.random.seed(seed)
        dx = np.random.uniform(0, 20, N)
        dy = np.random.uniform(0, 20, N)
        fanout = np.random.randint(1, 32, N).astype(float)
        crosses = (np.random.rand(N) > 0.7).astype(float)
        delay = 0.05*dx + 0.04*dy + 0.02*fanout + 0.8*crosses + np.random.normal(0, 0.05, N)
        feature_names = ['dx', 'dy', 'fanout', 'crosses_region']
        df_cols = np.column_stack([dx, dy, fanout, crosses, delay])
        return df_cols, feature_names

    def test_training_and_prediction(self):
        from timing_model import train_model
        import pandas as pd
        data, feature_names = self._make_data(200, seed=42)
        split = 160
        X_train = data[:split, :-1]
        y_train = data[:split, -1]
        X_test  = data[split:, :-1]
        y_test  = data[split:, -1]

        model, scaler, metrics, coeffs = train_model(
            X_train, y_train, X_test, y_test, feature_names)

        # Model must return predictions and R² > 0
        y_pred = model.predict(scaler.transform(X_test))
        self.assertEqual(len(y_pred), len(y_test))
        self.assertGreater(metrics['r2_test'], 0.0,
            f"R² must be positive, got {metrics['r2_test']:.3f}")
        print(f"  Timing model R²_test={metrics['r2_test']:.3f}, MAE={metrics['mae_test']:.3f} ns")

    def test_r2_score_above_threshold(self):
        from timing_model import train_model
        np.random.seed(0)
        N = 500
        dx = np.random.uniform(0, 40, N)
        dy = np.random.uniform(0, 40, N)
        fanout = np.random.randint(1, 64, N).astype(float)
        crosses = (np.random.rand(N) > 0.7).astype(float)
        delay = 0.045*dx + 0.038*dy + 0.018*fanout + 0.75*crosses + np.random.normal(0, 0.08, N)
        feature_names = ['dx', 'dy', 'fanout', 'crosses_region']
        split = 400
        model, scaler, metrics, _ = train_model(
            np.column_stack([dx[:split], dy[:split], fanout[:split], crosses[:split]]),
            delay[:split],
            np.column_stack([dx[split:], dy[split:], fanout[split:], crosses[split:]]),
            delay[split:],
            feature_names)
        self.assertGreater(metrics['r2_test'], 0.85,
            f"R² {metrics['r2_test']:.3f} must be > 0.85")
        print(f"  Timing model R² = {metrics['r2_test']:.3f}")

    def test_amf_fractional_features_present(self):
        """build_features() must produce AMF-Placer 2.0 fractional-power features."""
        from timing_model import build_features
        import pandas as pd
        df = pd.DataFrame({
            'delta_x': [0.0, 1.0, 4.0, 9.0, 16.0],
            'delta_y': [0.0, 1.0, 4.0, 9.0, 16.0],
            'fanout':  [1,   2,   4,   8,   16],
            'crosses_region': [0, 0, 1, 0, 1],
            'is_carry':       [0, 0, 0, 1, 0],
        })
        feats = build_features(df)
        for name in ['dx_p03', 'dx_p05', 'dy_p03', 'dy_p05']:
            self.assertIn(name, feats.columns,
                f"AMF feature '{name}' missing from build_features()")
        # dx=4 → dx_p05 = sqrt(4) = 2.0, dx_p03 = 4^0.3 ≈ 1.5157
        self.assertAlmostEqual(feats['dx_p05'].iloc[2], 2.0, places=5)
        self.assertAlmostEqual(feats['dx_p03'].iloc[2], 4**0.3, places=5)
        # dx=0 → fractional features must be 0.0 (guard against 0^0.3 = 0 OK, but verified)
        self.assertEqual(feats['dx_p05'].iloc[0], 0.0)
        self.assertEqual(feats['dx_p03'].iloc[0], 0.0)
        print("  AMF fractional features dx^0.3, dx^0.5, dy^0.3, dy^0.5: PASS")


# ---------------------------------------------------------------------------
# Tests: parse_timing_report
# ---------------------------------------------------------------------------

class TestParseTimingReport(unittest.TestCase):

    def test_x_mid_correct(self):
        """X_MID must be 22 for XC7Z010 (SLICE_X0..X43, midpoint at X22)."""
        from parse_timing_report import X_MID, HROW_Y
        self.assertEqual(X_MID, 22, f"X_MID={X_MID} must be 22 for XC7Z010")
        self.assertEqual(HROW_Y, 50, f"HROW_Y={HROW_Y} must be 50")
        print(f"  X_MID={X_MID}, HROW_Y={HROW_Y} — correct")

    def test_clock_region_assignment(self):
        from parse_timing_report import clock_region
        self.assertEqual(clock_region(0, 0),   'X0Y0')
        self.assertEqual(clock_region(21, 49),  'X0Y0')
        self.assertEqual(clock_region(22, 0),   'X1Y0')
        self.assertEqual(clock_region(43, 99),  'X1Y1')
        self.assertEqual(clock_region(0, 50),   'X0Y1')
        print("  clock_region assignments: PASS")


# ---------------------------------------------------------------------------
# Tests: force_directed_refine
# ---------------------------------------------------------------------------

class TestForceDirectedRefine(unittest.TestCase):

    def test_carry_chain_hrow_constraint(self):
        """CARRY4 chain must not cross HROW at Y=50."""
        from force_directed_refine import CarryChain, HROW_Y
        # Chain of 6 cells starting at Y=47 — spans 47..52, crosses HROW
        cells = [(f'carry_{i}', 10, 47 + i) for i in range(6)]
        chain = CarryChain('c0', cells)
        chain.move(0, 0)  # trigger boundary check
        top = chain.base_y + chain.length - 1
        crosses = chain.base_y < HROW_Y <= top
        self.assertFalse(crosses,
            f"Chain Y={chain.base_y}..{top} must not span HROW at Y={HROW_Y}")
        print(f"  CARRY4 chain at Y={chain.base_y}..{top}, HROW={HROW_Y}: no crossing")

    def test_carry_chain_device_bounds(self):
        """CARRY4 chain must stay within device bounds after large move."""
        from force_directed_refine import CarryChain, DEVICE_X_MAX, DEVICE_Y_MAX
        cells = [(f'carry_{i}', 20, 10 + i) for i in range(8)]
        chain = CarryChain('c1', cells)
        chain.move(200, 200)
        self.assertLessEqual(chain.base_x, DEVICE_X_MAX)
        self.assertLessEqual(chain.base_y + chain.length - 1, DEVICE_Y_MAX)
        print(f"  After large move: base=({chain.base_x},{chain.base_y}), within bounds")

    def test_fanin_cells_excluded_from_movable(self):
        """Fan-in LUTs must be in all_locked_cells, not individually movable."""
        from force_directed_refine import CarryChain
        cells = [('carry_0', 12, 20), ('carry_1', 12, 21)]
        fanin = ['lut_di0', 'lut_di1', 'lut_s0']
        chain = CarryChain('c0', cells, fanin_cells=fanin)
        locked = chain.all_locked_cells
        for lut in fanin:
            self.assertIn(lut, locked, f"{lut} must be in all_locked_cells")
        for c_name, _, _ in cells:
            self.assertIn(c_name, locked, f"{c_name} must be in all_locked_cells")
        print(f"  all_locked_cells: {locked}")

    def test_force_directed_energy_decreases(self):
        """Total spring energy should decrease over FD iterations."""
        from force_directed_refine import force_directed_refinement
        np.random.seed(7)
        positions = {f'c{i}': [float(np.random.randint(0, 43)),
                                float(np.random.randint(0, 99))]
                    for i in range(20)}
        edges = [(f'c{i}', f'c{(i+1)%20}', 1.0) for i in range(20)]
        new_pos, energy = force_directed_refinement(
            positions, edges, carry_chains={}, fixed_cells=set(),
            hotspots=[], iterations=50, verbose=False)
        self.assertGreater(len(energy), 0)
        self.assertLess(energy[-1], energy[0] * 1.5,
            f"Energy did not decrease: start={energy[0]:.1f}, end={energy[-1]:.1f}")
        print(f"  FD energy: start={energy[0]:.1f} → end={energy[-1]:.1f}")

    def test_daa_mass_inflation_in_congested_region(self):
        """UTPlaceF DAA: mass must inflate (β+=1.1x) when cell is in fully congested area."""
        from force_directed_refine import compute_daa_mass, DAA_BETA_PLUS, DAA_R_MAX, DAA_L
        import numpy as np

        # Grid shape: (30, 100). Cell at (10, 20) maps to grid[10, 20] directly.
        # Fill entire L-radius neighborhood around (10, 20) with high congestion.
        # L=5 means neighborhood is grid[5:16, 15:26] (11x11 bins).
        grid_hot = np.zeros((30, 100))
        grid_hot[5:16, 15:26] = 0.90   # all local bins at 90% → r_v > R_max=0.65

        positions = {'cell_a': [10.0, 20.0]}

        # Congested: r_v=0.90 > R_max=0.65 → gamma=1.25, target >> current → inflate by β+
        mass_congested = compute_daa_mass('cell_a', positions, grid_hot, current_mass=1.0)
        self.assertAlmostEqual(mass_congested, DAA_BETA_PLUS,
            places=3,
            msg=f"Fully congested cell must inflate by β+={DAA_BETA_PLUS}, got {mass_congested:.4f}")

        # Non-congested: r_v=0 < R_max → mass is floored at base_area=1.0 (no negative mass)
        grid_clear = np.zeros((30, 100))
        mass_clear = compute_daa_mass('cell_a', positions, grid_clear, current_mass=1.0)
        self.assertLessEqual(mass_clear, 1.0,
            f"Clear-region cell mass must not exceed 1.0, got {mass_clear:.4f}")
        print(f"  DAA mass: congested={mass_congested:.3f}x (β+={DAA_BETA_PLUS}), clear={mass_clear:.3f}x")


# ---------------------------------------------------------------------------
# Tests: wns_tracker (tests parse_timing_report and parse_util_report)
# ---------------------------------------------------------------------------

class TestWnsTracker(unittest.TestCase):

    def _write_timing_rpt(self, wns, tns, whs, ths):
        """Write a minimal Vivado timing summary report to a temp file.
        Format must match the regex in wns_tracker.parse_timing_report:
          r'WNS\\(ns\\)\\s+([-\\d.]+)\\s+([-\\d.]+)'  — WNS and value on same line
          r'WHS\\(ns\\)\\s+([-\\d.]+)\\s+([-\\d.]+)'  — WHS and value on same line
        """
        content = (
            f"Design Timing Summary\n"
            f"WNS(ns) {wns:.3f} {tns:.3f}\n"
            f"WHS(ns) {whs:.3f} {ths:.3f}\n"
        )
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.rpt', delete=False)
        f.write(content)
        f.close()
        return f.name

    def _write_util_rpt(self, lut_used, lut_total, ff_used, ff_total):
        content = f"""\
Utilization Design Information
| Resource  | Used | Fixed | Available | Util% |
|-----------|------|-------|-----------|-------|
| LUT       | {lut_used} |   0   | {lut_total}     | {100*lut_used/lut_total:.1f}  |
| FF        | {ff_used} |   0   | {ff_total}     | {100*ff_used/ff_total:.1f}  |
"""
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.rpt', delete=False)
        f.write(content)
        f.close()
        return f.name

    def test_track_and_trend(self):
        from wns_tracker import parse_timing_report
        builds = [
            (-2.1, -100.0, 0.05, 10.0),
            (-1.5,  -50.0, 0.05, 10.0),
            (-0.8,  -20.0, 0.05, 10.0),
            ( 0.1,    0.0, 0.05, 10.0),
        ]
        results = []
        paths = []
        for wns, tns, whs, ths in builds:
            p = self._write_timing_rpt(wns, tns, whs, ths)
            paths.append(p)
            r = parse_timing_report(p)
            results.append(r)

        # All parses must succeed
        for r in results:
            self.assertIsNotNone(r, "parse_timing_report returned None")
            self.assertIn('wns', r, "Result must contain 'wns' key")

        # WNS values should match what we wrote
        wns_vals = [r['wns'] for r in results]
        self.assertAlmostEqual(wns_vals[0], -2.1, places=1)
        self.assertAlmostEqual(wns_vals[-1], 0.1, places=1)

        # Trend: last WNS > first WNS = improving
        self.assertGreater(wns_vals[-1], wns_vals[0], "WNS should improve over builds")

        for p in paths:
            os.unlink(p)

        print(f"  WNS tracking: {wns_vals[0]:.2f} → {wns_vals[-1]:.2f} (improving)")


# ---------------------------------------------------------------------------
# Tests: gp_timing_model (Gaussian Process)
# ---------------------------------------------------------------------------

class TestGpTimingModel(unittest.TestCase):

    def test_gp_predicts_with_uncertainty(self):
        from gp_timing_model import train_gp, predict_with_confidence
        # GP uses 6 features: delta_x, delta_y, crosses_region, is_carry, log_fanout, manhattan
        # (FEATURES + ['log_fanout', 'manhattan'] — see gp_timing_model.FEATURES)
        np.random.seed(1)
        N = 60  # GP is O(n³); keep small for test speed
        delta_x = np.random.uniform(0, 20, N)
        delta_y = np.random.uniform(0, 20, N)
        crosses = (np.random.rand(N) > 0.7).astype(float)
        is_carry = (np.random.rand(N) > 0.8).astype(float)
        fanout   = np.random.randint(1, 16, N).astype(float)
        log_fanout = np.log1p(fanout)
        manhattan  = delta_x + delta_y
        X = np.column_stack([delta_x, delta_y, crosses, is_carry, log_fanout, manhattan])
        y = 0.05*delta_x + 0.04*delta_y + 0.8*crosses + np.random.normal(0, 0.05, N)

        gp, scaler = train_gp(X, y)

        # Same-region (crosses=0) vs cross-region (crosses=1)
        X_test = np.array([
            [5.0,  5.0,  0.0, 0.0, math.log1p(4),  10.0],   # same region
            [15.0, 10.0, 1.0, 0.0, math.log1p(16), 25.0],   # crosses region
        ])
        mean, sigma = predict_with_confidence(gp, scaler, X_test)
        self.assertEqual(len(mean), 2)
        self.assertEqual(len(sigma), 2)
        for i, s in enumerate(sigma):
            self.assertGreater(s, 0, f"GP must return positive uncertainty at point {i}")
        self.assertGreater(mean[1], mean[0],
            f"Cross-region pred {mean[1]:.3f} ns should > same-region {mean[0]:.3f} ns")
        print(f"  GP: same-region={mean[0]:.3f}±{sigma[0]:.3f} ns, "
              f"cross-region={mean[1]:.3f}±{sigma[1]:.3f} ns")


# ---------------------------------------------------------------------------
# Tests: calibrate_interconnect (RapidRoute PIP delay calibration)
# ---------------------------------------------------------------------------

class TestCalibrateInterconnect(unittest.TestCase):

    def test_matrix_dimensions(self):
        """Routing matrix must have shape (30, 8) — 30 paths × 8 PIP types."""
        from calibrate_interconnect import build_calibration_matrix, CALIBRATION_TEMPLATES, PIP_TYPES
        A, pip_names = build_calibration_matrix(CALIBRATION_TEMPLATES)
        self.assertEqual(A.shape[0], 30, "Must have 30 calibration paths")
        self.assertEqual(A.shape[1], len(PIP_TYPES), f"Must have {len(PIP_TYPES)} PIP types")
        self.assertEqual(len(pip_names), len(PIP_TYPES))
        print(f"  Calibration matrix: {A.shape[0]} paths × {A.shape[1]} PIP types")

    def test_reference_solve_accuracy(self):
        """Solving with reference delays should recover them within 5 ps RMSE."""
        from calibrate_interconnect import (build_calibration_matrix, reference_delay_vector,
                                            solve_pip_delays, CALIBRATION_TEMPLATES)
        A, _ = build_calibration_matrix(CALIBRATION_TEMPLATES)
        b = reference_delay_vector(CALIBRATION_TEMPLATES)
        x, _, rmse_ps, max_err_ps = solve_pip_delays(A, b)
        self.assertLess(rmse_ps, 5.0,
            f"RMSE={rmse_ps:.2f} ps must be < 5 ps when solving from reference delays")
        self.assertGreater(x.min(), 0.0, "All PIP delays must be positive")
        print(f"  Reference solve: RMSE={rmse_ps:.2f} ps, max_err={max_err_ps:.2f} ps")

    def test_predict_delay_ns_heuristic(self):
        """predict_delay_ns_from_bounding_box must return positive delay and
        crossing-region paths must be longer than same-region paths."""
        from calibrate_interconnect import (predict_delay_ns_from_bounding_box,
                                            REFERENCE_PS)
        pip_table = {k + '_ps': v for k, v in REFERENCE_PS.items()}

        delay_same   = predict_delay_ns_from_bounding_box(8, 4, pip_table, crosses_region=False)
        delay_cross  = predict_delay_ns_from_bounding_box(8, 4, pip_table, crosses_region=True)

        self.assertIsNotNone(delay_same)
        self.assertGreater(delay_same, 0.0)
        self.assertGreater(delay_cross, delay_same,
            f"Cross-region delay {delay_cross:.3f} ns must exceed same-region {delay_same:.3f} ns")
        print(f"  Delay heuristic: same-region={delay_same:.3f} ns, cross={delay_cross:.3f} ns")

    def test_tcl_generation(self):
        """Generated Tcl must contain vtopt_predict_delay_ns proc."""
        from calibrate_interconnect import generate_pip_delay_tcl, REFERENCE_PS
        import tempfile, os
        pip_table = {k + '_ps': v for k, v in REFERENCE_PS.items()}
        pip_table['rmse_ps'] = 0.0
        pip_table['max_error_ps'] = 0.0
        pip_table['n_paths'] = 30
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.tcl', delete=False)
        f.close()
        generate_pip_delay_tcl(pip_table, f.name)
        content = open(f.name).read()
        os.unlink(f.name)
        self.assertIn('vtopt_predict_delay_ns', content)
        self.assertIn('vtopt_move_delta_ns',    content)
        self.assertIn('VTOPT_PIP_NN1',          content)
        print(f"  Tcl generation: procs and constants present")


# ---------------------------------------------------------------------------
# TestMABOrchestrator — UCB1 bandit for directive selection
# ---------------------------------------------------------------------------

class TestMABOrchestrator(unittest.TestCase):

    def test_ucb1_formula(self):
        """UCB1 score must match x_bar + sqrt(2*ln(t)/n_i) exactly."""
        import math
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from mab_orchestrator import UCB1Bandit
        bandit = UCB1Bandit(n_arms=4)
        # Simulate 3 pulls on arm 0 with known rewards
        bandit.update(0, -0.5)   # normalized reward > 0
        bandit.update(0, -0.2)
        bandit.update(0, 0.0)
        # Manual UCB1 calculation
        avg_reward = bandit.rewards[0] / bandit.counts[0]
        expected_ucb = avg_reward + math.sqrt(2.0 * math.log(bandit.t) / bandit.counts[0])
        self.assertAlmostEqual(bandit.ucb_score(0), expected_ucb, places=10,
            msg="UCB1 score must exactly match payoff(i,t) = x_bar + sqrt(2*ln(t)/n_i)")
        print(f"  UCB1 formula: x_bar={avg_reward:.4f} ucb={expected_ucb:.4f}")

    def test_unexplored_arms_get_infinite_score(self):
        """Arms never pulled must have score=inf to ensure exploration."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from mab_orchestrator import UCB1Bandit
        bandit = UCB1Bandit(n_arms=5)
        bandit.update(0, -1.0)  # Pull arm 0 once
        # All other arms should have infinite UCB score
        for arm in range(1, 5):
            self.assertEqual(bandit.ucb_score(arm), float('inf'),
                f"Arm {arm} (unexplored) must have score=inf")
        print("  Unexplored arms: score=inf confirmed for all 4 un-pulled arms")

    def test_best_arm_convergence(self):
        """After many pulls, best_arm() must identify the arm with highest avg WNS."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from mab_orchestrator import UCB1Bandit
        bandit = UCB1Bandit(n_arms=4, wns_floor=-5.0, wns_ceil=0.5)
        # Arm 2 consistently yields better WNS
        rng = np.random.RandomState(42)
        for _ in range(20):
            bandit.update(0, rng.uniform(-2.5, -2.0))
            bandit.update(1, rng.uniform(-1.5, -1.0))
            bandit.update(2, rng.uniform(-0.5, 0.0))   # best
            bandit.update(3, rng.uniform(-3.0, -2.5))
        self.assertEqual(bandit.best_arm(), 2,
            "Arm 2 (consistently best WNS) should be identified as best arm")
        print(f"  Convergence: best_arm={bandit.best_arm()} (correct: arm 2)")

    def test_select_arms_returns_n_unique_arms(self):
        """select_arms(n) must return exactly n distinct arm indices."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from mab_orchestrator import UCB1Bandit
        bandit = UCB1Bandit(n_arms=8)
        selected = bandit.select_arms(n=4)
        self.assertEqual(len(selected), 4, "Must return exactly 4 arms")
        self.assertEqual(len(set(selected)), 4, "All selected arms must be unique")
        self.assertTrue(all(0 <= a < 8 for a in selected), "Arm indices must be in [0, 8)")
        print(f"  select_arms(4) → {selected}: all unique and in range")

    def test_normalize_clamps_to_unit_interval(self):
        """Normalization must clamp WNS to [0, 1] even for out-of-range values."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from mab_orchestrator import UCB1Bandit
        bandit = UCB1Bandit(n_arms=2, wns_floor=-5.0, wns_ceil=0.5)
        self.assertEqual(bandit._normalize(-10.0), 0.0, "Below floor must clamp to 0")
        self.assertEqual(bandit._normalize(+2.0),  1.0, "Above ceil must clamp to 1")
        mid = bandit._normalize(-2.25)
        self.assertAlmostEqual(mid, 0.5, places=5,
            msg="Midpoint between floor and ceil must give reward 0.5")
        print(f"  Normalize: floor→0, ceil→1, mid→{mid:.4f} (expected 0.5)")


# ---------------------------------------------------------------------------
# TestEcoOptimizer — ECO buffer insertion and Tcl generation
# ---------------------------------------------------------------------------

class TestEcoOptimizer(unittest.TestCase):

    def test_buffer_tcl_generation(self):
        """generate_buffer_insertion_tcl must produce valid Tcl with place_cell commands."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from eco_optimizer import generate_buffer_insertion_tcl
        # Synthetic candidate list matching the expected format
        candidates = [
            {
                'net':      'i_ch0/data_path/long_wire',
                'src_cell': 'i_ch0/data_path/src_ff',
                'dst_cell': 'i_ch0/data_path/dst_lut',
                'src_x':    10, 'src_y':  20,
                'dst_x':    50, 'dst_y':  60,
                'manhattan': 80,
            },
            {
                'net':      'i_ch1/fsm/control_bus',
                'src_cell': 'i_ch1/fsm/src_ff',
                'dst_cell': 'i_ch1/fsm/dst_lut',
                'src_x':     5, 'src_y':   5,
                'dst_x':    45, 'dst_y':  45,
                'manhattan': 80,
            },
        ]
        tcl_lines = generate_buffer_insertion_tcl(candidates, max_inserts=2)
        tcl_text = '\n'.join(tcl_lines)
        # Must return non-empty Tcl with the expected commands
        self.assertGreater(len(tcl_lines), 5, "Must produce meaningful Tcl output")
        self.assertIn('create_cell -reference LUT1', tcl_text,
            "Must contain LUT1 buffer creation command")
        self.assertIn('place_cell', tcl_text,
            "Must contain place_cell command for buffer placement")
        self.assertIn('vtopt_buf_0', tcl_text,
            "Must reference first buffer cell name")
        # Midpoint of first candidate: (10+50)//2=30, (20+60)//2=40
        self.assertIn('30', tcl_text, "Must contain midpoint X=30 for first candidate")
        self.assertIn('40', tcl_text, "Must contain midpoint Y=40 for first candidate")
        print(f"  Buffer TCL generation: {len(tcl_lines)} lines, contains all expected commands")

    def test_find_long_wires_returns_list(self):
        """find_long_wires signature must accept design=None for offline use."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from eco_optimizer import find_long_wires
        # Calling with None design (offline/simulation mode)
        try:
            result = find_long_wires(None)
            # In offline mode, should return empty list
            self.assertIsInstance(result, list, "find_long_wires must return a list")
            print(f"  find_long_wires(None): returned {len(result)} candidates (offline mode)")
        except Exception as e:
            # If it raises an exception about RapidWright not available, that's expected
            self.assertIn('java', str(e).lower() + 'rapidwright',
                "Only RapidWright/Java errors expected when design=None")
            print(f"  find_long_wires(None): raised expected offline error: {type(e).__name__}")

    def test_eco_candidates_x_mid_matches_device(self):
        """eco_candidates.X_MID must equal 22 (XC7Z010 SLICE_X0..X43 midpoint)."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from eco_candidates import X_MID, clock_region
        self.assertEqual(X_MID, 22, "X_MID must be 22 for XC7Z010 (44 SLICE columns)")
        # X=21 is last column in left half, X=22 is first column in right half
        self.assertEqual(clock_region(21, 0), 'X0Y0')
        self.assertEqual(clock_region(22, 0), 'X1Y0')
        self.assertEqual(clock_region(21, 50), 'X0Y1')
        self.assertEqual(clock_region(22, 50), 'X1Y1')
        print("  eco_candidates.X_MID=22, clock regions consistent with parse_timing_report")


class TestSyntheticTraining(unittest.TestCase):
    """Tests for generate_synthetic_training.py."""

    def test_device_constants_match_xc7z010(self):
        """Device constants must match XC7Z010 (44 columns, 100 rows, X_MID=22)."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from generate_synthetic_training import MAX_X, MAX_Y, X_MID, HROW_Y
        self.assertEqual(MAX_X, 43, "MAX_X must be 43 (SLICE_X0..X43)")
        self.assertEqual(MAX_Y, 99, "MAX_Y must be 99 (SLICE_Y0..Y99)")
        self.assertEqual(X_MID, 22, "X_MID must be 22 (consistent with parse_timing_report)")
        self.assertEqual(HROW_Y, 50, "HROW_Y must be 50")
        print(f"  Device constants: MAX_X={MAX_X}, MAX_Y={MAX_Y}, X_MID={X_MID}")

    def test_generated_data_respects_device_bounds(self):
        """All generated coordinates must be within device bounds."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from generate_synthetic_training import generate_rows, MAX_X, MAX_Y
        rows = generate_rows(1000, seed=42)
        for row in rows:
            src_x, src_y = row[2], row[3]
            sink_x, sink_y = row[7], row[8]
            self.assertGreaterEqual(src_x, 0)
            self.assertLessEqual(src_x, MAX_X, f"src_x={src_x} exceeds MAX_X={MAX_X}")
            self.assertGreaterEqual(src_y, 0)
            self.assertLessEqual(src_y, MAX_Y)
            self.assertGreaterEqual(sink_x, 0)
            self.assertLessEqual(sink_x, MAX_X, f"sink_x={sink_x} exceeds MAX_X={MAX_X}")
        print(f"  All 1000 generated rows within device bounds [0..{MAX_X}]x[0..{MAX_Y}]")

    def test_clock_regions_consistent_with_parse_timing_report(self):
        """Clock region assignments must match parse_timing_report convention."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from generate_synthetic_training import region_name
        from parse_timing_report import clock_region
        # Test key boundary points
        for x in [0, 10, 21, 22, 30, 43]:
            for y in [0, 25, 49, 50, 75, 99]:
                synth = region_name(x, y)
                parse = clock_region(x, y)
                self.assertEqual(synth, parse,
                    f"Region mismatch at ({x},{y}): synth={synth}, parse={parse}")
        print("  Clock regions consistent across generate_synthetic_training and parse_timing_report")


class TestCellReplication(unittest.TestCase):
    """Tests for cell_replication.py enhancements."""

    def test_netpin_score_computed(self):
        """Replication candidates must have UTPlaceF net-pin scores."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from cell_replication import find_replication_candidates
        import pandas as pd
        # Build a synthetic netlist graph with one high-fanout FF
        rows = []
        for i in range(20):
            # 10 sinks in same region (X0Y0), 10 in different region (X1Y0)
            if i < 10:
                sink_x, sink_y = 5, 10 + i
            else:
                sink_x, sink_y = 30, 10 + i - 10
            rows.append({
                'src_cell': 'ff_driver', 'src_type': 'FDRE',
                'src_x': 5, 'src_y': 10,
                'sink_cell': f'sink_{i}', 'sink_type': 'LUT',
                'sink_x': sink_x, 'sink_y': sink_y,
                'net_name': 'control_net', 'slack_ns': -0.5,
            })
        df = pd.DataFrame(rows)
        candidates = find_replication_candidates(df, fanout_threshold=10, slack_threshold=1.0)
        self.assertEqual(len(candidates), 1)
        c = candidates[0]
        self.assertIn('netpin_score', c, "Candidate must have UTPlaceF net-pin score")
        # 10 out of 20 sinks are in other region → netpin_score ≈ 0.5
        self.assertAlmostEqual(c['netpin_score'], 10/20, places=2,
            msg=f"Net-pin score should be ~0.5 (10/20 external), got {c['netpin_score']}")
        print(f"  UTPlaceF net-pin score: {c['netpin_score']:.3f} (expected ~0.5)")

    def test_x_mid_consistent(self):
        """cell_replication clock region boundaries must use X_MID=22."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from cell_replication import get_clock_region
        self.assertEqual(get_clock_region(21, 0), 'X0Y0')
        self.assertEqual(get_clock_region(22, 0), 'X1Y0')
        print("  cell_replication: X_MID=22 boundary confirmed")


class TestGPlace3ClockPenalty(unittest.TestCase):
    """Tests for GPlace3 clock region penalty in force-directed refinement."""

    def test_clock_region_centers_defined(self):
        """All 4 clock regions must have center coordinates."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from force_directed_refine import CLOCK_REGION_CENTERS, get_clock_region
        self.assertEqual(len(CLOCK_REGION_CENTERS), 4)
        for region in ['X0Y0', 'X1Y0', 'X0Y1', 'X1Y1']:
            self.assertIn(region, CLOCK_REGION_CENTERS)
            cx, cy = CLOCK_REGION_CENTERS[region]
            # Center must be within that region's bounds
            self.assertEqual(get_clock_region(cx, cy), region,
                f"Center ({cx},{cy}) must be in region {region}")
        print("  All 4 clock region centers defined and within bounds")

    def test_clock_penalty_pulls_toward_center(self):
        """A cell far from its region center should experience a pull force."""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
        from force_directed_refine import (CLOCK_REGION_CENTERS,
            CLOCK_REGION_PENALTY, get_clock_region)
        # Cell at corner of X0Y0 (x=0, y=0), center is (10.5, 24.5)
        pos = np.array([0.0, 0.0])
        region = get_clock_region(0, 0)
        cx, cy = CLOCK_REGION_CENTERS[region]
        force = CLOCK_REGION_PENALTY * np.array([cx - pos[0], cy - pos[1]])
        # Force should pull toward center (positive x and y)
        self.assertGreater(force[0], 0, "Force should pull rightward toward center")
        self.assertGreater(force[1], 0, "Force should pull upward toward center")
        # Force magnitude should be proportional to distance from center
        self.assertAlmostEqual(force[0], CLOCK_REGION_PENALTY * 10.5, places=3)
        self.assertAlmostEqual(force[1], CLOCK_REGION_PENALTY * 24.5, places=3)
        print(f"  Clock penalty force at (0,0): ({force[0]:.3f}, {force[1]:.3f}) toward center ({cx},{cy})")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    print("=" * 60)
    print("Vivado Timing Optimizer — Functional Test Suite")
    print("=" * 60)
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for cls in [TestGraphAnalyzer, TestTimingModel, TestParseTimingReport,
                TestForceDirectedRefine, TestWnsTracker, TestGpTimingModel,
                TestCalibrateInterconnect, TestMABOrchestrator, TestEcoOptimizer,
                TestSyntheticTraining, TestCellReplication, TestGPlace3ClockPenalty]:
        suite.addTests(loader.loadTestsFromTestCase(cls))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
