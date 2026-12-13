from pathlib import Path

HERE = Path(__file__).parent

tpl = (HERE / "report_template.html").read_text()
subs = {
    "__DATA_JSON__": (HERE / "report_data.json").read_text(),
    "__VARIANT_JSON__": (HERE / "variant_compare.json").read_text(),
    "__MONTHLY_JSON__": (HERE / "monthly_data.json").read_text(),
    "__PF_JSON__": (HERE / "pf_breakdown.json").read_text(),
    "__LIVE_LEDGER_JSON__": (HERE / "live_ledger_data.json").read_text(),
    "__WIDTH_JSON__": (HERE / "width_sweep.json").read_text(),
    "__CORR_JSON__": (HERE / "market_corr.json").read_text(),
    "__MULTI_JSON__": (HERE / "multi_position_sweep.json").read_text(),
    "__MULTI_LEDGER_JSON__": (HERE / "multi_position_trades.json").read_text(),
}
out = tpl
for k, v in subs.items():
    out = out.replace(k, v)

(HERE / "report.html").write_text(out)
print(f"wrote report.html ({len(out)} bytes)")
