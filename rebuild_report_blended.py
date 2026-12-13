"""
Rebuilds report_blended.html from report_blended_template.html by substituting
the current contents of blended_portfolio_data.json (backtest) and
live_trades_blend_data.json (live) into the template's two placeholders.

The template's build script that originally did this was lost at some point
(not the first time in this repo -- same pattern as the missing Range-Fade/
ATR-Momentum backtest engines) -- this is a from-scratch reconstruction based
on reading the template's own placeholder markers directly. Run this any time
either JSON file is updated and you want report_blended.html to reflect it:

    python3 rebuild_report_blended.py
"""
import json
from pathlib import Path

HERE = Path(__file__).parent
TEMPLATE = HERE / 'report_blended_template.html'
OUT = HERE / 'report_blended.html'
BLEND_JSON = HERE / 'blended_portfolio_data.json'
LIVE_JSON = HERE / 'live_trades_blend_data.json'


def main():
    template = TEMPLATE.read_text()
    blend = json.loads(BLEND_JSON.read_text())
    live = json.loads(LIVE_JSON.read_text())

    out = template.replace('__BLEND_JSON__', json.dumps(blend))
    out = out.replace('__LIVE_TRADES_JSON__', json.dumps(live))

    if '__BLEND_JSON__' in out or '__LIVE_TRADES_JSON__' in out:
        raise SystemExit('A placeholder was not substituted -- check the template markers.')

    OUT.write_text(out)
    print(f'written {OUT} ({len(out)} bytes). Live trades: {len(live["trades"])}, '
          f'sum_pnl_dollar={live["summary"]["sum_pnl_dollar"]}')


if __name__ == '__main__':
    main()
