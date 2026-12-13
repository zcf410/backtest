#!/bin/bash
set -e
echo "=== run_variants.py ==="
python3 run_variants.py
echo "=== rebuild_variant_compare.py ==="
python3 rebuild_variant_compare.py
echo "=== width_sweep.py ==="
python3 width_sweep.py
echo "=== premium_ratio_sweep.py ==="
python3 premium_ratio_sweep.py
echo "=== trend_filter_sweep.py ==="
python3 trend_filter_sweep.py
echo "=== market_corr.py ==="
python3 market_corr.py
echo "=== backtest_multi.py ==="
python3 backtest_multi.py
echo "=== ALL DONE ==="
