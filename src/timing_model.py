#!/usr/bin/env python3
#============================================================================
# File:     src/timing_model.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Trains a multivariate linear regression timing model from routed Vivado
#   designs.  The model predicts net routing delay from placement features:
#
#     delay = w1*dx + w2*dy + w3*fanout + w4*crosses_region
#             + w5*is_carry + w6*dx*dy + w7*fanout^2 + bias
#
#   Why linear regression (not XGBoost/RF):
#   - Smooth gradients for critical path surgery scoring (trees create
#     discontinuities that confuse hill-climbing)
#   - Runs natively in Vivado Tcl via `expr` — zero Python round-trip
#     during surgery (100x faster than Python subprocess calls)
#   - 7-series routing delay is physically dominated by RC wire constants
#     (linear with distance) + discrete clock-region crossing penalties
#   - Interaction terms (dx*dy, fanout^2) capture non-linearities
#
#   Outputs:
#   - Model coefficients (JSON)
#   - Tcl expr formula (timing_model_lut.tcl) for in-Vivado use
#   - Validation metrics (R^2, MAE, scatter plot)
#   - Per-cell-type model variants (optional)
#
# Usage:
#   python3 tools/timing_model.py --file /tmp/vtopt_timing_training.csv
#   python3 tools/timing_model.py --file data.csv --out-tcl tools/timing_model_lut.tcl
#   python3 tools/timing_model.py --file data.csv --per-type  # train per cell-type
#
# Target: R^2 > 0.85, MAE < 0.3 ns on held-out test set
#============================================================================

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.model_selection import train_test_split
from sklearn.metrics import mean_absolute_error, r2_score
from sklearn.preprocessing import StandardScaler


# ---- Feature engineering ---------------------------------------------------

def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """Build feature matrix from raw training data."""
    features = pd.DataFrame()

    # Primary features (physically motivated)
    features['delta_x'] = df['delta_x'].astype(float)
    features['delta_y'] = df['delta_y'].astype(float)
    features['fanout'] = df['fanout'].astype(float)
    features['crosses_region'] = df['crosses_region'].astype(float)
    features['is_carry'] = df['is_carry'].astype(float)

    # Interaction terms (capture non-linear routing effects)
    features['dx_dy'] = features['delta_x'] * features['delta_y']
    features['fanout_sq'] = features['fanout'] ** 2

    # Manhattan distance (composite feature)
    features['manhattan'] = features['delta_x'] + features['delta_y']

    # Diagonal distance (Euclidean proxy)
    features['diag'] = np.sqrt(features['delta_x']**2 + features['delta_y']**2)

    # Log fanout (diminishing returns on very high fanout)
    features['log_fanout'] = np.log1p(features['fanout'])

    # AMF-Placer 2.0 fractional-power features (Δx^0.3, Δx^0.5, Δy^0.3, Δy^0.5)
    # 7-series routing delay is sub-linear with distance: long routes use faster spine
    # resources, so delay grows slower than linearly.
    # Reference: AMF-Placer 2.0, Eq.(7): T_net = a0·Δx^0.3 + a1·Δx^0.5 + ...
    dx_safe = np.maximum(features['delta_x'], 0.0)
    dy_safe = np.maximum(features['delta_y'], 0.0)
    features['dx_p03'] = np.power(dx_safe, 0.3)
    features['dx_p05'] = np.sqrt(dx_safe)
    features['dy_p03'] = np.power(dy_safe, 0.3)
    features['dy_p05'] = np.sqrt(dy_safe)

    # Source/sink type encoding (one-hot for most common types)
    for col in ['src_type', 'sink_type']:
        if col in df.columns:
            for cell_type in ['LUT', 'FF', 'CARRY', 'DSP', 'BRAM', 'SRL', 'MUX']:
                features[f'{col}_{cell_type}'] = (df[col] == cell_type).astype(float)

    return features


CORE_FEATURES = [
    'delta_x', 'delta_y', 'fanout', 'crosses_region', 'is_carry',
    'dx_dy', 'fanout_sq', 'log_fanout',
    'dx_p03', 'dx_p05', 'dy_p03', 'dy_p05',
]

EXTENDED_FEATURES = CORE_FEATURES + [
    'manhattan', 'diag', 'log_fanout',
    'src_type_LUT', 'src_type_FF', 'src_type_CARRY', 'src_type_DSP',
    'src_type_BRAM', 'src_type_SRL', 'src_type_MUX',
    'sink_type_LUT', 'sink_type_FF', 'sink_type_CARRY', 'sink_type_DSP',
    'sink_type_BRAM', 'sink_type_SRL', 'sink_type_MUX',
]


# ---- Model training --------------------------------------------------------

def train_model(X_train, y_train, X_test, y_test, feature_names, alpha=1.0):
    """Train Ridge regression and return model + metrics."""
    scaler = StandardScaler()
    X_train_scaled = scaler.fit_transform(X_train)
    X_test_scaled = scaler.transform(X_test)

    model = Ridge(alpha=alpha)
    model.fit(X_train_scaled, y_train)

    y_pred_train = model.predict(X_train_scaled)
    y_pred_test = model.predict(X_test_scaled)

    metrics = {
        'r2_train': float(r2_score(y_train, y_pred_train)),
        'r2_test': float(r2_score(y_test, y_pred_test)),
        'mae_train': float(mean_absolute_error(y_train, y_pred_train)),
        'mae_test': float(mean_absolute_error(y_test, y_pred_test)),
        'n_train': len(y_train),
        'n_test': len(y_test),
    }

    # Extract unscaled coefficients for Tcl expr formula
    # y = w_scaled @ ((x - mean) / std) + bias
    # y = (w_scaled / std) @ x + (bias - w_scaled @ mean / std)
    w_scaled = model.coef_
    means = scaler.mean_
    stds = scaler.scale_

    w_unscaled = w_scaled / stds
    bias_unscaled = float(model.intercept_ - np.sum(w_scaled * means / stds))

    coefficients = {}
    for name, w in zip(feature_names, w_unscaled):
        coefficients[name] = float(w)
    coefficients['bias'] = bias_unscaled

    return model, scaler, metrics, coefficients


# ---- Tcl export ------------------------------------------------------------

def generate_tcl_formula(coefficients: dict, feature_names: list) -> str:
    """Generate a Tcl expr formula from model coefficients."""
    lines = []
    lines.append('#============================================================================')
    lines.append('# File:     src/timing_model_lut.tcl')
    lines.append('# Author:   Nils_Achermann')
    lines.append('# Version:  1.0 (auto-generated by timing_model.py)')
    lines.append(f'# Date:     2026-03-26')
    lines.append('#')
    lines.append('# Description:')
    lines.append('#   Auto-generated Tcl timing model for 7-series net delay prediction.')
    lines.append('#   Trained from routed Vivado timing data via multivariate linear')
    lines.append('#   regression.  Used by critical_path_surgery.tcl to score candidate')
    lines.append('#   placement moves without re-running route_design.')
    lines.append('#')
    lines.append('#   Model: delay_ns = w1*dx + w2*dy + w3*fanout + w4*crosses_region')
    lines.append('#                    + w5*is_carry + w6*dx*dy + w7*fanout^2')
    lines.append('#                    + w8*log(1+fanout) + bias')
    lines.append('#')
    lines.append('# Usage:')
    lines.append('#   source tools/timing_model_lut.tcl')
    lines.append('#   set delay [tme_predict_delay $dx $dy $fanout $crosses_region $is_carry]')
    lines.append('#============================================================================')
    lines.append('')
    lines.append('# ---- model coefficients (auto-generated, do not edit) -------------------')

    # Write coefficients as Tcl variables
    for name in feature_names:
        val = coefficients.get(name, 0.0)
        lines.append(f'set tme_w_{name} {val:.8f}')
    lines.append(f'set tme_bias {coefficients["bias"]:.8f}')
    lines.append('')

    # Write prediction proc using core features only
    lines.append('# ---- prediction procedure ------------------------------------------------')
    lines.append('# Predict net routing delay (ns) from placement features.')
    lines.append('# Arguments:')
    lines.append('#   dx             - |sink_x - src_x|  (SLICE columns)')
    lines.append('#   dy             - |sink_y - src_y|  (SLICE rows)')
    lines.append('#   fanout         - number of sink pins on the net')
    lines.append('#   crosses_region - 1 if src and sink are in different clock regions')
    lines.append('#   is_carry       - 1 if source cell is a CARRY primitive')
    lines.append('proc tme_predict_delay {dx dy fanout crosses_region is_carry} {')
    lines.append('    global tme_w_delta_x tme_w_delta_y tme_w_fanout')
    lines.append('    global tme_w_crosses_region tme_w_is_carry')
    lines.append('    global tme_w_dx_dy tme_w_fanout_sq tme_w_log_fanout')
    lines.append('    global tme_w_dx_p03 tme_w_dx_p05 tme_w_dy_p03 tme_w_dy_p05 tme_bias')
    lines.append('')
    lines.append('    # Derived features')
    lines.append('    set dx_dy [expr {$dx * $dy}]')
    lines.append('    set fanout_sq [expr {$fanout * $fanout}]')
    lines.append('    set log_fanout [expr {log(1.0 + $fanout)}]')
    lines.append('    # AMF-Placer 2.0 fractional-power features (sub-linear distance scaling)')
    lines.append('    set dx_p03 [expr {$dx > 0.0 ? pow($dx, 0.3) : 0.0}]')
    lines.append('    set dx_p05 [expr {$dx > 0.0 ? sqrt($dx) : 0.0}]')
    lines.append('    set dy_p03 [expr {$dy > 0.0 ? pow($dy, 0.3) : 0.0}]')
    lines.append('    set dy_p05 [expr {$dy > 0.0 ? sqrt($dy) : 0.0}]')
    lines.append('')
    lines.append('    # Linear model prediction (with AMF-Placer 2.0 fractional features)')
    lines.append('    set delay [expr {')
    lines.append('        $tme_w_delta_x      * $dx')
    lines.append('      + $tme_w_delta_y      * $dy')
    lines.append('      + $tme_w_fanout        * $fanout')
    lines.append('      + $tme_w_crosses_region * $crosses_region')
    lines.append('      + $tme_w_is_carry      * $is_carry')
    lines.append('      + $tme_w_dx_dy         * $dx_dy')
    lines.append('      + $tme_w_fanout_sq     * $fanout_sq')
    lines.append('      + $tme_w_log_fanout    * $log_fanout')
    lines.append('      + $tme_w_dx_p03        * $dx_p03')
    lines.append('      + $tme_w_dx_p05        * $dx_p05')
    lines.append('      + $tme_w_dy_p03        * $dy_p03')
    lines.append('      + $tme_w_dy_p05        * $dy_p05')
    lines.append('      + $tme_bias')
    lines.append('    }]')
    lines.append('')
    lines.append('    # Clamp to non-negative (routing delay cannot be negative)')
    lines.append('    if {$delay < 0.0} { set delay 0.0 }')
    lines.append('')
    lines.append('    return $delay')
    lines.append('}')
    lines.append('')
    lines.append('# ---- batch prediction (path total) --------------------------------------')
    lines.append('# Estimate total path delay by summing per-net delay predictions.')
    lines.append('# Takes a list of {dx dy fanout crosses_region is_carry} tuples.')
    lines.append('proc tme_predict_path_delay {net_features_list} {')
    lines.append('    set total 0.0')
    lines.append('    foreach nf $net_features_list {')
    lines.append('        lassign $nf dx dy fanout cr ic')
    lines.append('        set total [expr {$total + [tme_predict_delay $dx $dy $fanout $cr $ic]}]')
    lines.append('    }')
    lines.append('    return $total')
    lines.append('}')
    lines.append('')
    lines.append('# ---- delta scoring (for surgery) ----------------------------------------')
    lines.append('# Compare delay at current placement vs candidate placement.')
    lines.append('# Returns negative value if candidate is better (lower delay).')
    lines.append('proc tme_score_move {dx_current dy_current dx_candidate dy_candidate \\')
    lines.append('                     fanout crosses_current crosses_candidate is_carry} {')
    lines.append('    set delay_current   [tme_predict_delay $dx_current   $dy_current   $fanout $crosses_current   $is_carry]')
    lines.append('    set delay_candidate [tme_predict_delay $dx_candidate $dy_candidate $fanout $crosses_candidate $is_carry]')
    lines.append('    return [expr {$delay_candidate - $delay_current}]')
    lines.append('}')
    lines.append('')
    lines.append('puts "INFO \\[timing_model_lut\\] Timing model loaded."')
    lines.append(f'puts "  Core features: delta_x, delta_y, fanout, crosses_region, is_carry, dx*dy, fanout^2, AMF fractional dx/dy^0.3/0.5"')

    return '\n'.join(lines) + '\n'


# ---- Validation plot -------------------------------------------------------

def save_scatter_plot(y_test, y_pred, output_path: str, metrics: dict):
    """Save a predicted vs actual scatter plot."""
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt

        fig, ax = plt.subplots(1, 1, figsize=(8, 6))
        ax.scatter(y_test, y_pred, alpha=0.1, s=2, color='steelblue')

        # Perfect prediction line
        vmin = min(y_test.min(), y_pred.min())
        vmax = max(y_test.max(), y_pred.max())
        ax.plot([vmin, vmax], [vmin, vmax], 'r--', linewidth=1, label='Perfect')

        ax.set_xlabel('Actual Delay (ns)')
        ax.set_ylabel('Predicted Delay (ns)')
        ax.set_title(f'Timing Model Validation\n'
                     f'R² = {metrics["r2_test"]:.4f}, '
                     f'MAE = {metrics["mae_test"]:.4f} ns, '
                     f'N = {metrics["n_test"]}')
        ax.legend()
        ax.grid(True, alpha=0.3)

        fig.tight_layout()
        fig.savefig(output_path, dpi=150)
        plt.close(fig)
        print(f"  Scatter plot: {output_path}")
    except ImportError:
        print("  (matplotlib not available — skipping scatter plot)")


# ---- Main ------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(
        description='Train Manhattan distance timing model for 7-series'
    )
    p.add_argument('--file', default='/tmp/vtopt_timing_training.csv',
                   help='Training data CSV (from timing_model_export.tcl)')
    p.add_argument('--target', default='net_delay_ns',
                   help='Target column to predict (default: net_delay_ns)')
    p.add_argument('--out-json', default='/tmp/vtopt_timing_model.json',
                   help='Output JSON with coefficients and metrics')
    p.add_argument('--out-tcl', default='',
                   help='Output Tcl formula file (default: auto from --file)')
    p.add_argument('--out-plot', default='/tmp/vtopt_timing_model_scatter.png',
                   help='Output scatter plot image')
    p.add_argument('--alpha', type=float, default=1.0,
                   help='Ridge regularization strength')
    p.add_argument('--test-size', type=float, default=0.2,
                   help='Test set fraction (default: 0.2)')
    p.add_argument('--per-type', action='store_true',
                   help='Train separate models per source cell type')
    p.add_argument('--extended', action='store_true',
                   help='Use extended feature set (includes cell type encoding)')
    args = p.parse_args()

    # ---- load data ---------------------------------------------------------
    csv_path = Path(args.file)
    if not csv_path.exists():
        print(f"Training data not found: {args.file}")
        print("Generate it in Vivado with: source tools/timing_model_export.tcl")
        sys.exit(1)

    print(f"\n=== Timing Model Training ===")
    print(f"Input: {args.file}")

    df = pd.read_csv(args.file)
    print(f"Rows loaded: {len(df)}")

    # ---- validate target column --------------------------------------------
    if args.target not in df.columns:
        print(f"Target column '{args.target}' not found in CSV.")
        print(f"Available columns: {', '.join(df.columns)}")
        sys.exit(1)

    # ---- filter invalid rows -----------------------------------------------
    initial_len = len(df)
    df = df[df['delta_x'] >= 0]
    df = df[df['delta_y'] >= 0]

    # Remove rows where target is zero or negative (invalid)
    target = df[args.target].astype(float)
    df = df[target > 0]
    target = df[args.target].astype(float)

    print(f"Rows after filtering: {len(df)} (dropped {initial_len - len(df)})")

    if len(df) < 100:
        print("ERROR: Not enough valid training data (need >= 100 rows).")
        sys.exit(1)

    # ---- build features ----------------------------------------------------
    all_features = build_features(df)

    if args.extended:
        feature_names = [f for f in EXTENDED_FEATURES if f in all_features.columns]
    else:
        feature_names = [f for f in CORE_FEATURES if f in all_features.columns]

    X = all_features[feature_names].values
    y = target.values

    print(f"Features: {', '.join(feature_names)}")
    print(f"Target: {args.target}")

    # ---- train/test split --------------------------------------------------
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=args.test_size, random_state=42
    )

    # ---- train global model ------------------------------------------------
    print(f"\n--- Global Model ---")
    model, scaler, metrics, coefficients = train_model(
        X_train, y_train, X_test, y_test, feature_names, alpha=args.alpha
    )

    print(f"  R² train: {metrics['r2_train']:.4f}")
    print(f"  R² test:  {metrics['r2_test']:.4f}")
    print(f"  MAE train: {metrics['mae_train']:.4f} ns")
    print(f"  MAE test:  {metrics['mae_test']:.4f} ns")
    print(f"  N train: {metrics['n_train']}, N test: {metrics['n_test']}")

    # Quality assessment
    if metrics['r2_test'] >= 0.85:
        quality = "GOOD"
    elif metrics['r2_test'] >= 0.70:
        quality = "ACCEPTABLE"
    else:
        quality = "POOR — consider adding polynomial features (--extended)"
    print(f"  Quality: {quality}")

    # Print coefficients
    print(f"\n  Coefficients:")
    for name in feature_names:
        print(f"    {name:20s} = {coefficients[name]:+.6f}")
    print(f"    {'bias':20s} = {coefficients['bias']:+.6f}")

    # ---- per-type models (optional) ----------------------------------------
    per_type_results = {}
    if args.per_type and 'src_type' in df.columns:
        print(f"\n--- Per-Type Models ---")
        for cell_type in df['src_type'].unique():
            mask = df['src_type'] == cell_type
            if mask.sum() < 50:
                print(f"  {cell_type}: skipped ({mask.sum()} rows, need >= 50)")
                continue

            X_t = all_features.loc[mask, feature_names].values
            y_t = target[mask].values

            if len(X_t) < 50:
                continue

            X_tr, X_te, y_tr, y_te = train_test_split(
                X_t, y_t, test_size=args.test_size, random_state=42
            )

            _, _, m, c = train_model(X_tr, y_tr, X_te, y_te, feature_names, args.alpha)
            per_type_results[cell_type] = {'metrics': m, 'coefficients': c}

            print(f"  {cell_type:8s}: R²={m['r2_test']:.4f}, "
                  f"MAE={m['mae_test']:.4f} ns, N={mask.sum()}")

    # ---- save JSON output --------------------------------------------------
    output = {
        'model_type': 'ridge_regression',
        'alpha': args.alpha,
        'target': args.target,
        'feature_names': feature_names,
        'coefficients': coefficients,
        'metrics': metrics,
        'quality': quality,
    }
    if per_type_results:
        output['per_type'] = per_type_results

    json_path = args.out_json
    with open(json_path, 'w') as f:
        json.dump(output, f, indent=2)
    print(f"\nJSON output: {json_path}")

    # ---- generate Tcl formula ----------------------------------------------
    tcl_path = args.out_tcl
    if not tcl_path:
        tcl_path = str(csv_path.parent / 'vtopt_timing_model_lut.tcl')

    tcl_content = generate_tcl_formula(coefficients, feature_names)
    with open(tcl_path, 'w') as f:
        f.write(tcl_content)
    print(f"Tcl formula: {tcl_path}")

    # ---- save scatter plot -------------------------------------------------
    y_pred_test = model.predict(scaler.transform(X_test))
    save_scatter_plot(y_test, y_pred_test, args.out_plot, metrics)

    # ---- summary -----------------------------------------------------------
    print(f"\n=== Summary ===")
    print(f"  Global model R²: {metrics['r2_test']:.4f} ({quality})")
    print(f"  Global model MAE: {metrics['mae_test']:.4f} ns")
    if per_type_results:
        best_type = max(per_type_results, key=lambda k: per_type_results[k]['metrics']['r2_test'])
        print(f"  Best per-type: {best_type} (R²={per_type_results[best_type]['metrics']['r2_test']:.4f})")
    print(f"\n  To use in Vivado: source {tcl_path}")
    print(f"  Example: set delay [tme_predict_delay 5 10 4 1 0]")


if __name__ == '__main__':
    main()
