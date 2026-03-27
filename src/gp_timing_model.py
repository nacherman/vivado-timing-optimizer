#!/usr/bin/env python3
#============================================================================
# File:     src/gp_timing_model.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Gaussian Process (GP) timing model for FPGA routing delay prediction.
#   Unlike the Ridge regression model (timing_model.py), this provides:
#
#   1. UNCERTAINTY ESTIMATES — know when the model is confident vs uncertain.
#      Surgery only moves cells when the GP says "I'm confident this is better"
#      (sigma < threshold).  Near high-fanout or CARRY4 paths, it falls back
#      to Vivado-reported delays.
#
#   2. ACTIVE LEARNING CANDIDATES — identifies which net segments would most
#      improve model accuracy if measured (highest predictive variance).
#
#   3. NON-LINEAR KERNEL — the Matérn 5/2 kernel handles the discontinuous
#      delay jumps from clock-region crossings better than linear regression.
#
#   GP vs Ridge trade-off:
#   - GP is O(n³) to train → only train on real routed paths (n < 5000)
#   - Ridge is O(n·p²) → scales to 100k synthetic rows
#   - Use GP for real data validation; use Ridge for live Tcl predictions
#
# Usage:
#   # Train on real extracted features
#   python3 src/gp_timing_model.py \
#       --file /tmp/vtopt_real_timing_features.csv \
#       --out-json /tmp/vtopt_gp_model.json
#
#   # Compare GP vs Ridge on the same data
#   python3 src/gp_timing_model.py \
#       --file /tmp/vtopt_timing_training_v2.csv \
#       --compare-ridge /tmp/vtopt_timing_model_v2.json
#
# License:  MIT
#============================================================================

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

try:
    from sklearn.gaussian_process import GaussianProcessRegressor
    from sklearn.gaussian_process.kernels import Matern, WhiteKernel, ConstantKernel
    from sklearn.preprocessing import StandardScaler
    from sklearn.model_selection import train_test_split
    from sklearn.metrics import r2_score, mean_absolute_error
except ImportError:
    print("ERROR: scikit-learn required. Run: pip install scikit-learn")
    sys.exit(1)

# GP is O(n³), so cap training rows
GP_MAX_TRAIN_ROWS = 2000
TARGET = 'net_delay_ns'

FEATURES = ['delta_x', 'delta_y', 'crosses_region', 'is_carry']


def load_data(csv_path, max_rows=GP_MAX_TRAIN_ROWS):
    df = pd.read_csv(csv_path)
    df = df.dropna(subset=FEATURES + [TARGET])
    df = df[df[TARGET] > 0]

    # Derived features
    df['log_fanout'] = np.log1p(df['fanout'])
    df['manhattan'] = df['delta_x'] + df['delta_y']

    features = FEATURES + ['log_fanout', 'manhattan']

    # Sample if too large (GP can't handle 100k rows)
    if len(df) > max_rows:
        print(f"  GP: Sampling {max_rows} rows from {len(df)} (GP is O(n³))")
        df = df.sample(max_rows, random_state=42)

    X = df[features].values.astype(float)
    y = df[TARGET].values.astype(float)
    return X, y, features, df


def build_kernel():
    """
    Matérn 5/2 kernel: handles the semi-smooth routing delay surface.
    - Better than RBF for functions with kinks (like clock-region crossings)
    - ConstantKernel: global amplitude
    - WhiteKernel: measurement noise (routing congestion variance)
    """
    amplitude = ConstantKernel(constant_value=1.0, constant_value_bounds=(0.1, 100.0))
    matern = Matern(
        length_scale=np.ones(len(FEATURES) + 2),  # per-feature length scale
        length_scale_bounds=(0.01, 100.0),
        nu=2.5,  # 2.5 = smooth but not infinitely differentiable
    )
    noise = WhiteKernel(noise_level=0.1, noise_level_bounds=(0.001, 10.0))
    return amplitude * matern + noise


def train_gp(X_train, y_train):
    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X_train)

    kernel = build_kernel()
    gp = GaussianProcessRegressor(
        kernel=kernel,
        n_restarts_optimizer=5,
        normalize_y=True,
        random_state=42,
    )
    gp.fit(X_scaled, y_train)
    return gp, scaler


def evaluate_gp(gp, scaler, X_test, y_test):
    X_scaled = scaler.transform(X_test)
    y_pred, y_std = gp.predict(X_scaled, return_std=True)

    r2 = r2_score(y_test, y_pred)
    mae = mean_absolute_error(y_test, y_pred)

    # Calibration: check if true values fall within predicted intervals
    within_1sigma = np.mean(np.abs(y_test - y_pred) <= y_std)
    within_2sigma = np.mean(np.abs(y_test - y_pred) <= 2 * y_std)
    mean_sigma = np.mean(y_std)

    return {
        'r2': r2, 'mae': mae,
        'within_1sigma': within_1sigma,
        'within_2sigma': within_2sigma,
        'mean_sigma': mean_sigma,
        'y_pred': y_pred,
        'y_std': y_std,
    }


def find_uncertain_points(gp, scaler, X, sigma_threshold=0.3):
    """
    Return indices of high-uncertainty points (sigma > threshold).
    These are candidates for active learning — measuring them in Vivado
    would most improve the model.
    """
    X_scaled = scaler.transform(X)
    _, y_std = gp.predict(X_scaled, return_std=True)
    uncertain = np.where(y_std > sigma_threshold)[0]
    return uncertain, y_std


def predict_with_confidence(gp, scaler, candidates):
    """
    Predict routing delay + confidence interval for a list of move candidates.
    Returns (mean, sigma) pairs.  High sigma = don't trust, use Vivado report.
    """
    X = np.array(candidates, dtype=float)
    X_scaled = scaler.transform(X)
    y_pred, y_std = gp.predict(X_scaled, return_std=True)
    return y_pred, y_std


def compare_with_ridge(gp, scaler, X_test, y_test, ridge_json_path):
    """Compare GP predictions against the Ridge regression model."""
    with open(ridge_json_path) as f:
        ridge = json.load(f)

    w = ridge.get('weights', {})
    b = ridge.get('bias', 0.0)

    # Reconstruct Ridge features (must match timing_model.py core features)
    # X columns: delta_x, delta_y, crosses_region, is_carry, log_fanout, manhattan
    ridge_pred = []
    for row in X_test:
        dx, dy, cr, carry, log_fo, manhattan = row
        fo_linear = math.expm1(log_fo)  # undo log1p
        fo_sq = fo_linear * fo_linear
        dx_dy = dx * dy
        d = (w.get('delta_x', 0) * dx
             + w.get('delta_y', 0) * dy
             + w.get('fanout', 0) * fo_linear
             + w.get('crosses_region', 0) * cr
             + w.get('is_carry', 0) * carry
             + w.get('dx_dy', 0) * dx_dy
             + w.get('fanout_sq', 0) * fo_sq
             + w.get('log_fanout', 0) * log_fo
             + b)
        ridge_pred.append(max(0, d))

    ridge_pred = np.array(ridge_pred)
    gp_pred, _ = predict_with_confidence(gp, scaler,
                                          [list(r) for r in X_test])

    r2_ridge = r2_score(y_test, ridge_pred)
    r2_gp = r2_score(y_test, gp_pred)
    mae_ridge = mean_absolute_error(y_test, ridge_pred)
    mae_gp = mean_absolute_error(y_test, gp_pred)

    print(f"\n=== GP vs Ridge Comparison ===")
    print(f"  {'Model':12s}  {'R²':8s}  {'MAE (ns)':10s}")
    print(f"  {'Ridge':12s}  {r2_ridge:8.4f}  {mae_ridge:10.4f}")
    print(f"  {'GP Matérn':12s}  {r2_gp:8.4f}  {mae_gp:10.4f}")
    winner = "GP" if r2_gp > r2_ridge else "Ridge"
    print(f"  Winner: {winner}")

    # Note why
    if r2_gp > r2_ridge:
        print("  GP wins: captures non-linear kernel interactions")
    else:
        print("  Ridge wins: GP probably overfits small real dataset")
        print("  Recommendation: use Ridge for Tcl, GP for uncertainty only")


def main():
    p = argparse.ArgumentParser(description='GP timing model with uncertainty estimates')
    p.add_argument('--file', required=True, help='Training CSV (timing features)')
    p.add_argument('--max-rows', type=int, default=GP_MAX_TRAIN_ROWS,
                   help=f'Max training rows (GP is O(n³), default {GP_MAX_TRAIN_ROWS})')
    p.add_argument('--out-json', default='/tmp/vtopt_gp_model.json',
                   help='Output model parameters JSON')
    p.add_argument('--compare-ridge', default=None,
                   help='Ridge JSON to compare against')
    p.add_argument('--sigma-threshold', type=float, default=0.30,
                   help='Uncertainty threshold for flagging unreliable predictions')
    args = p.parse_args()

    print(f"=== Gaussian Process Timing Model ===")
    print(f"  File:       {args.file}")
    print(f"  Max rows:   {args.max_rows} (GP is O(n³) — use Ridge for 100k+)")
    print(f"  Sigma thresh: {args.sigma_threshold} ns")
    print()

    X, y, features, df = load_data(args.file, args.max_rows)
    print(f"  Loaded {len(X)} rows, features: {features}")

    X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2, random_state=42)

    print(f"  Training GP on {len(X_train)} rows...")
    gp, scaler = train_gp(X_train, y_train)
    print(f"  Kernel: {gp.kernel_}")

    print(f"\n--- GP Evaluation ---")
    ev = evaluate_gp(gp, scaler, X_test, y_test)
    print(f"  R²:             {ev['r2']:.4f}")
    print(f"  MAE:            {ev['mae']:.4f} ns")
    print(f"  Mean sigma:     {ev['mean_sigma']:.4f} ns")
    print(f"  Within 1σ:      {ev['within_1sigma']:.1%}  (ideal: 68%)")
    print(f"  Within 2σ:      {ev['within_2sigma']:.1%}  (ideal: 95%)")

    # Calibration note
    if ev['within_1sigma'] > 0.80:
        print("  → Model OVER-CONFIDENT (sigma too small)")
    elif ev['within_1sigma'] < 0.55:
        print("  → Model UNDER-CONFIDENT (sigma too large) — noisy training data")
    else:
        print("  → Calibration: GOOD")

    # Uncertain points
    uncertain, sigmas = find_uncertain_points(gp, scaler, X, args.sigma_threshold)
    print(f"\n  High-uncertainty segments: {len(uncertain)}/{len(X)}")
    print(f"  These should use Vivado-reported delays (not GP prediction)")

    # Validate on real Phase 16 critical path segments
    print(f"\n--- Validation: Phase 16 Critical Path ---")
    real_paths = [
        # [dx, dy, cross, carry, log_fanout, manhattan]  real_delay
        ([21, 30, 0, 0, math.log1p(4),   21+30], 0.874, "BRAM->LUT3"),
        ([3,  3,  0, 1, math.log1p(16),  3+3  ], 0.758, "LUT3->CARRY"),
        ([1,  2,  0, 1, math.log1p(1),   1+2  ], 0.425, "CARRY->LUT4"),
        ([8,  20, 1, 0, math.log1p(1299), 8+20 ], 3.744, "FF->LUT(hfo)"),
        ([19, 44, 1, 0, math.log1p(1299), 19+44], 5.037, "LUT->FF(worst)"),
    ]

    total_real = 0
    total_pred = 0
    for feat, real, name in real_paths:
        pred, sigma = predict_with_confidence(gp, scaler, [feat])
        pred = max(0, pred[0])
        sigma = sigma[0]
        conf = "CONFIDENT" if sigma < args.sigma_threshold else "UNCERTAIN"
        print(f"  {name:18s}: real={real:.3f}  GP={pred:.3f}±{sigma:.3f} ns  [{conf}]")
        if name not in ("FF->LUT(hfo)", "LUT->FF(worst)"):
            total_real += real
            total_pred += pred

    print(f"\n  Routing total (without high-fanout):")
    print(f"    Real:     {total_real:.3f} ns")
    print(f"    GP pred:  {total_pred:.3f} ns")

    # Compare with Ridge if provided
    if args.compare_ridge:
        compare_with_ridge(gp, scaler,
                           [r[0] for r in real_paths],
                           [r[1] for r in real_paths],
                           args.compare_ridge)

    # Save model info (kernel params, scaler means/stds)
    model_data = {
        'model': 'GaussianProcessRegressor',
        'kernel': 'Matern(nu=2.5) + WhiteKernel',
        'features': features,
        'n_train': len(X_train),
        'r2_test': ev['r2'],
        'mae_test': ev['mae'],
        'within_1sigma': ev['within_1sigma'],
        'within_2sigma': ev['within_2sigma'],
        'mean_sigma_ns': ev['mean_sigma'],
        'sigma_threshold_ns': args.sigma_threshold,
        'scaler_mean': scaler.mean_.tolist(),
        'scaler_std': scaler.scale_.tolist(),
        'uncertainty_recommendation':
            "Use GP sigma < sigma_threshold for confident predictions. "
            "Fall back to Vivado-reported delay when sigma >= threshold.",
    }
    with open(args.out_json, 'w') as f:
        json.dump(model_data, f, indent=2)
    print(f"\n  GP model metadata: {args.out_json}")
    print(f"  Note: GP cannot be exported to Tcl (non-parametric).")
    print(f"        Use Ridge (timing_model_lut.tcl) for live Vivado scoring.")
    print(f"        Use GP for: uncertainty-aware surgery candidate filtering.")


if __name__ == '__main__':
    main()
