#!/usr/bin/env python3
#============================================================================
# File:     src/wns_tracker.py
# Author:   Nils_Achermann
# Version:  1.1
# Date:     2026-03-26
#
# Description:
#   Scans Vivado timing and utilisation reports in a directory (default /tmp)
#   and builds a regression table showing WNS, THS, LUT%, FF%, DSP, BRAM
#   per phase or build tag.
#
#   Any build with WNS < 0 is flagged FAIL; the script exits with status 1
#   if any regressions are found, making it usable as a CI gate.
#
# Usage:
#   python3 tools/wns_tracker.py [--dir /tmp] [--pattern "ufis_phase*_timing.rpt"]
#   python3 tools/wns_tracker.py --dir /tmp --pattern "mdi_*_timing.rpt"
#
# Output:
#   /tmp/vtopt_wns_regression.csv
#   /tmp/vtopt_wns_report.md
#============================================================================

import argparse
import glob
import re
import sys
from pathlib import Path


def parse_timing_report(path: str) -> dict:
    """Parse WNS and THS from a Vivado timing summary report."""
    wns = tns = whs = ths = None
    try:
        with open(path) as f:
            for line in f:
                if wns is None:
                    m = re.search(
                        r'WNS\(ns\)\s+([-\d.]+)\s+([-\d.]+)', line)
                    if m:
                        wns = float(m.group(1))
                        tns = float(m.group(2))
                m2 = re.search(r'WHS\(ns\)\s+([-\d.]+)\s+([-\d.]+)', line)
                if m2 and whs is None:
                    whs = float(m2.group(1))
                    ths = float(m2.group(2))
                if wns is not None and whs is not None:
                    break
    except OSError:
        pass
    return {'wns': wns, 'tns': tns, 'whs': whs, 'ths': ths}


def parse_util_report(path: str) -> dict:
    """Parse LUT, FF, DSP, BRAM utilisation from a Vivado util report."""
    result = {k: None for k in ('lut', 'lut_pct', 'ff', 'ff_pct',
                                 'dsp', 'bram')}
    try:
        with open(path) as f:
            for line in f:
                if result['lut'] is None:
                    m = re.search(
                        r'Slice LUTs\s*\|\s*(\d+)\s*\|\s*\d+\s*\|\s*\d+\s*\|\s*([\d.]+)',
                        line)
                    if m:
                        result['lut']     = int(m.group(1))
                        result['lut_pct'] = float(m.group(2))
                if result['ff'] is None:
                    m = re.search(
                        r'Slice Registers\s*\|\s*(\d+)\s*\|\s*\d+\s*\|\s*\d+\s*\|\s*([\d.]+)',
                        line)
                    if m:
                        result['ff']     = int(m.group(1))
                        result['ff_pct'] = float(m.group(2))
                if result['dsp'] is None:
                    m = re.search(r'DSPs\s*\|\s*(\d+)', line)
                    if m:
                        result['dsp'] = int(m.group(1))
                if result['bram'] is None:
                    m = re.search(r'Block RAM Tile\s*\|\s*([\d.]+)', line)
                    if m:
                        result['bram'] = float(m.group(1))
    except OSError:
        pass
    return result


def main():
    p = argparse.ArgumentParser(description='WNS regression tracker')
    p.add_argument('--dir',     default='/tmp',
                   help='Directory to scan for reports (default: /tmp)')
    p.add_argument('--pattern', default='*timing*.rpt',
                   help='Glob pattern for timing reports')
    p.add_argument('--out-csv', default='/tmp/vtopt_wns_regression.csv')
    p.add_argument('--out-md',  default='/tmp/vtopt_wns_report.md')
    args = p.parse_args()

    timing_files = sorted(glob.glob(f"{args.dir}/{args.pattern}"))
    if not timing_files:
        print(f"No files matching {args.dir}/{args.pattern}")
        sys.exit(0)

    rows = []
    for tf in timing_files:
        tag  = Path(tf).stem
        uf   = tf.replace('timing', 'util')
        td   = parse_timing_report(tf)
        ud   = parse_util_report(uf) if Path(uf).exists() else {}
        wns  = td.get('wns')
        status = 'PASS' if wns is not None and wns >= 0 else 'FAIL'
        rows.append({'tag': tag, 'status': status, **td, **ud})

    # Write CSV
    with open(args.out_csv, 'w') as f:
        f.write('tag,status,wns_ns,tns_ns,whs_ns,lut,lut_pct,ff,ff_pct,dsp,bram\n')
        for r in rows:
            f.write(
                f"{r['tag']},{r['status']},"
                f"{r.get('wns','')},{r.get('tns','')},{r.get('whs','')},"
                f"{r.get('lut','')},{r.get('lut_pct','')},{r.get('ff','')},"
                f"{r.get('ff_pct','')},{r.get('dsp','')},{r.get('bram','')}\n"
            )

    # Write Markdown report
    with open(args.out_md, 'w') as f:
        f.write('# WNS Regression Report\n\n')
        f.write('| Tag | Status | WNS (ns) | THS | LUT% | FF% | DSP | BRAM |\n')
        f.write('|-----|--------|----------|-----|------|-----|-----|------|\n')
        for r in rows:
            mark = '**FAIL**' if r['status'] == 'FAIL' else 'PASS'
            wns_s  = f"{r['wns']:+.3f}" if r.get('wns') is not None else '—'
            ths_s  = f"{r['whs']:+.3f}" if r.get('whs') is not None else '—'
            lut_s  = f"{r['lut_pct']:.1f}" if r.get('lut_pct') else '—'
            ff_s   = f"{r['ff_pct']:.1f}" if r.get('ff_pct') else '—'
            dsp_s  = str(r.get('dsp', '—'))
            bram_s = str(r.get('bram', '—'))
            f.write(f'| {r["tag"]} | {mark} | {wns_s} | {ths_s} | '
                    f'{lut_s} | {ff_s} | {dsp_s} | {bram_s} |\n')

        fail_count = sum(1 for r in rows if r['status'] == 'FAIL')
        f.write(f'\n**{fail_count} failure(s) across {len(rows)} builds.**\n')

    print(f"Scanned {len(timing_files)} report(s).")
    print(f"CSV:      {args.out_csv}")
    print(f"Markdown: {args.out_md}")

    fail_count = sum(1 for r in rows if r['status'] == 'FAIL')
    if fail_count:
        print(f"\nFAIL: {fail_count} build(s) with WNS < 0 ns")
        sys.exit(1)
    print("All builds PASS timing.")


if __name__ == '__main__':
    main()
