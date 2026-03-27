#!/usr/bin/env python3
#============================================================================
# File:     src/parse_qor_suggestions.py
# Author:   Nils_Achermann
# Version:  1.0
# Date:     2026-03-26
#
# Description:
#   Parses Vivado's report_qor_suggestions output and extracts actionable
#   timing closure recommendations.  Groups suggestions by category
#   (pipeline register, control set reduction, RAM output register, etc.)
#   and prioritizes by estimated timing impact.
#
#   Vivado's built-in ML engine analyzes the routed design and suggests
#   specific RTL or constraint changes.  This script makes those suggestions
#   machine-readable for integration into the optimization pipeline.
#
# Usage:
#   python3 tools/parse_qor_suggestions.py [--file /tmp/vtopt_qor_suggest.rpt]
#   python3 tools/parse_qor_suggestions.py --file report.rpt --out-json /tmp/qor.json
#
# Output:
#   Console summary + optional JSON file
#============================================================================

import argparse
import json
import re
import sys
from pathlib import Path


# Suggestion categories and their timing impact weight (higher = more impactful)
CATEGORY_WEIGHTS = {
    'PIPELINE':       10,  # Add pipeline register
    'CONTROL_SET':     8,  # Reduce control sets
    'RAM_OUTPUT_REG':  9,  # Add output register to RAM
    'FANOUT':          7,  # Reduce high fanout
    'RETIMING':        8,  # Enable retiming
    'DSP_PIPELINE':    9,  # Add DSP pipeline stages
    'CARRY_CHAIN':     6,  # Carry chain optimization
    'OTHER':           3,  # Unclassified
}


def classify_suggestion(text: str) -> str:
    """Classify a QoR suggestion line into a category."""
    text_lower = text.lower()
    if any(k in text_lower for k in ['pipeline', 'pipelining', 'register stage']):
        return 'PIPELINE'
    if any(k in text_lower for k in ['control set', 'control_set']):
        return 'CONTROL_SET'
    if any(k in text_lower for k in ['ram output', 'bram output', 'block ram']):
        return 'RAM_OUTPUT_REG'
    if any(k in text_lower for k in ['fanout', 'fan-out', 'replication']):
        return 'FANOUT'
    if any(k in text_lower for k in ['retim', 'retime']):
        return 'RETIMING'
    if any(k in text_lower for k in ['dsp', 'dsp48']):
        return 'DSP_PIPELINE'
    if any(k in text_lower for k in ['carry', 'carry4']):
        return 'CARRY_CHAIN'
    return 'OTHER'


def parse_qor_report(path: str) -> list:
    """Parse a Vivado QoR suggestions report file."""
    suggestions = []
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError as e:
        print(f"Error reading {path}: {e}", file=sys.stderr)
        return suggestions

    current_suggestion = []
    in_suggestion = False

    for line in lines:
        stripped = line.strip()

        # Detect suggestion boundaries
        # Vivado QoR reports use dashed lines and numbered suggestions
        if re.match(r'^-{20,}', stripped):
            if current_suggestion:
                text = ' '.join(current_suggestion)
                category = classify_suggestion(text)
                suggestions.append({
                    'text': text,
                    'category': category,
                    'weight': CATEGORY_WEIGHTS.get(category, 3),
                    'lines': list(current_suggestion),
                })
                current_suggestion = []
            in_suggestion = False
            continue

        # Look for suggestion markers
        if re.match(r'^\d+\.\s', stripped) or re.match(r'^SUGGEST-', stripped):
            if current_suggestion:
                text = ' '.join(current_suggestion)
                category = classify_suggestion(text)
                suggestions.append({
                    'text': text,
                    'category': category,
                    'weight': CATEGORY_WEIGHTS.get(category, 3),
                    'lines': list(current_suggestion),
                })
            current_suggestion = [stripped]
            in_suggestion = True
        elif in_suggestion and stripped:
            current_suggestion.append(stripped)

    # Handle last suggestion
    if current_suggestion:
        text = ' '.join(current_suggestion)
        category = classify_suggestion(text)
        suggestions.append({
            'text': text,
            'category': category,
            'weight': CATEGORY_WEIGHTS.get(category, 3),
            'lines': list(current_suggestion),
        })

    return suggestions


def main():
    p = argparse.ArgumentParser(description='Parse Vivado QoR suggestions')
    p.add_argument('--file', default='/tmp/vtopt_qor_suggest.rpt',
                   help='Path to QoR suggestions report')
    p.add_argument('--out-json', default='',
                   help='Output JSON file (optional)')
    args = p.parse_args()

    if not Path(args.file).exists():
        print(f"QoR report not found: {args.file}")
        print("Generate it in Vivado with: report_qor_suggestions -file <path>")
        sys.exit(0)

    suggestions = parse_qor_report(args.file)

    if not suggestions:
        print("No QoR suggestions found in report.")
        sys.exit(0)

    # Sort by weight (most impactful first)
    suggestions.sort(key=lambda s: s['weight'], reverse=True)

    # Group by category
    categories = {}
    for s in suggestions:
        cat = s['category']
        if cat not in categories:
            categories[cat] = []
        categories[cat].append(s)

    # Print summary
    print(f"\n=== Vivado QoR Suggestions Summary ===")
    print(f"Total suggestions: {len(suggestions)}\n")

    for cat in sorted(categories.keys(),
                      key=lambda c: CATEGORY_WEIGHTS.get(c, 0), reverse=True):
        items = categories[cat]
        weight = CATEGORY_WEIGHTS.get(cat, 3)
        print(f"  {cat} (priority {weight}/10): {len(items)} suggestion(s)")
        for item in items[:3]:  # Show top 3 per category
            # Truncate long text
            text = item['text'][:100]
            print(f"    - {text}")
        if len(items) > 3:
            print(f"    ... and {len(items) - 3} more")
        print()

    # Write JSON output
    if args.out_json:
        with open(args.out_json, 'w') as f:
            json.dump({
                'total': len(suggestions),
                'categories': {k: len(v) for k, v in categories.items()},
                'suggestions': suggestions,
            }, f, indent=2)
        print(f"JSON output: {args.out_json}")


if __name__ == '__main__':
    main()
