import json
import re

REPORT = '../ic_report.html'

base = json.load(open('../ic_final_strategy_data.json'))
final_data = {
    'summaries': base['summaries'],
    'cum_series': base['cum_series'],
    'trades': base['trades'],
}
monthly = json.load(open('ic_monthly_data_extended.json'))

final_json = json.dumps(final_data, allow_nan=False)
monthly_json = json.dumps(monthly, allow_nan=False)

html = open(REPORT, encoding='utf-8').read()

html2, n1 = re.subn(
    r'(<script id="final-data" type="application/json">)(.*?)(</script>)',
    lambda m: m.group(1) + final_json.replace('\\', '\\\\') + m.group(3),
    html, count=1, flags=re.S)
assert n1 == 1, 'final-data script tag not found'

html3, n2 = re.subn(
    r'(<script id="monthly-data" type="application/json">)(.*?)(</script>)',
    lambda m: m.group(1) + monthly_json.replace('\\', '\\\\') + m.group(3),
    html2, count=1, flags=re.S)
assert n2 == 1, 'monthly-data script tag not found'

# Round-trip validate before writing
m1 = re.search(r'<script id="final-data" type="application/json">(.*?)</script>', html3, re.S)
m2 = re.search(r'<script id="monthly-data" type="application/json">(.*?)</script>', html3, re.S)
check1 = json.loads(m1.group(1))
check2 = json.loads(m2.group(1))
assert len(check1['trades']) == len(base['trades'])
assert check1['summaries']['SPX']['n'] == base['summaries']['SPX']['n']
print('round-trip OK: final-data trades=', len(check1['trades']),
      'SPX n=', check1['summaries']['SPX']['n'], 'QQQ n=', check1['summaries']['QQQ']['n'])
print('monthly SPX last entry:', check2['SPX'][-1])
print('monthly QQQ last entry:', check2['QQQ'][-1])

open(REPORT, 'w', encoding='utf-8').write(html3)
print('wrote', REPORT)
