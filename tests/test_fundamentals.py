import unittest
from unittest.mock import patch

from portfolio.fundamentals import FLOWS, TAGS, analyze, pe_history


class FundamentalsTests(unittest.TestCase):
    def setUp(self):
        facts = {}
        for i in range(6):
            year = 2018 + i
            values = dict(revenue=100 * 1.1**i, cfo=30 * 1.1**i, capex=10 * 1.1**i,
                          current=15, long=30, cash=5, equity=60, ebit=20, pretax=10,
                          tax=2, shares=100-i)
            for key, value in values.items():
                unit = 'shares' if key == 'shares' else 'USD'
                series = facts.setdefault(TAGS[key][0], {'units': {unit: []}})['units'][unit]
                fact = dict(end=f'{year}-12-31', filed=f'{year+1}-02-01', form='10-K', val=value)
                if key in FLOWS:
                    fact['start'] = f'{year}-01-01'
                if key == 'shares':
                    fact['accn'] = str(year)
                    if i:
                        series.append(dict(fact, end=f'{year-1}-12-31', val=value+1))
                series.append(fact)
        self.payload = {'entityName': 'Sample', 'facts': {'us-gaap': facts}}

    def test_six_observations(self):
        result = analyze(self.payload)
        summary = result['summary']
        for key, expected in dict(revenue_growth=10, fcf_growth=10, roic=16, share_change=-5, margin=20).items():
            self.assertAlmostEqual(summary[key], expected)
        self.assertAlmostEqual(summary['net_debt_fcf'], 2 / 1.1**5)
        self.assertEqual(len(result['years']), 5)

    def test_missing_capex_is_not_zero(self):
        self.payload['facts']['us-gaap'][TAGS['capex'][0]]['units']['USD'].pop()
        result = analyze(self.payload)
        self.assertIsNone(result['years'][-1]['fcf'])
        self.assertIsNone(result['summary']['margin'])
        self.assertAlmostEqual(result['summary']['roic'], 16)

    def test_graph_history_is_not_limited_by_summary_window(self):
        facts = self.payload['facts']['us-gaap']
        for year in range(2010, 2018):
            for key, amount in [('cfo', 30), ('capex', 10)]:
                facts[TAGS[key][0]]['units']['USD'].append(dict(
                    start=f'{year}-01-01', end=f'{year}-12-31', form='10-K',
                    filed=f'{year+1}-02-01', val=amount))
        result = analyze(self.payload)
        self.assertEqual(len(result['history']), 14)
        self.assertEqual(result['history'][0]['fcf'], 20)
        self.assertEqual(len(result['earnings']), 14)
        self.assertEqual(len(result['years']), 5)

    def test_pe_uses_original_eps_and_contemporaneous_close(self):
        original = dict(start='2023-01-01', end='2023-12-31', form='10-K', filed='2024-02-04', val=5)
        comparative = dict(original, filed='2025-02-04', val=0.5)
        self.payload['facts']['us-gaap']['EarningsPerShareDiluted'] = {
            'units': {'USD/shares': [comparative, original]}}
        analysis = analyze(self.payload)
        chart = {'currency': 'USD', 'points': [{'date': '2024-02-02', 'raw_close': 100, 'close': 10}]}
        with patch('portfolio.fundamentals.lookup', return_value=analysis), patch('portfolio.market.fetch_chart', return_value=chart):
            history = pe_history('TEST')
        self.assertEqual(history[-1]['pe'], 20)
        self.assertIsNone(history[-2]['pe'])

    def test_broadcom_debt_and_split_restated_comparatives(self):
        self.payload['cik'] = 1730168
        facts = self.payload['facts']['us-gaap']
        facts['LongTermDebtAndCapitalLeaseObligationsCurrent'] = facts.pop('DebtCurrent')
        shares = facts['CommonStockSharesOutstanding']['units']['shares']
        # A later filing restates one comparative, but not the oldest year.
        shares.append(dict(shares[-1], accn='restatement', filed='2024-12-12', val=950))
        result = analyze(self.payload)
        self.assertAlmostEqual(result['summary']['roic'], 16)
        self.assertAlmostEqual(result['summary']['net_debt_fcf'], 2 / 1.1**5)
        self.assertEqual(result['years'][-1]['shares'], 950)
        self.assertAlmostEqual(result['summary']['share_change'], -5)

    def test_share_change_handles_forward_and_reverse_splits_without_ticker_rules(self):
        shares = self.payload['facts']['us-gaap']['CommonStockSharesOutstanding']['units']['shares']
        for item in shares:
            if item['accn'] in ('2020', '2021'):
                item['val'] *= 20
        result = analyze(self.payload)
        self.assertAlmostEqual(result['summary']['share_change'], -5)
        self.assertAlmostEqual(result['years'][1]['share_change'], 100 * (98/99 - 1))
        self.assertEqual(result['years'][-1]['shares'], 95)

    def test_share_change_requires_comparable_counts(self):
        shares = self.payload['facts']['us-gaap']['CommonStockSharesOutstanding']['units']['shares']
        shares[:] = [item for item in shares if not (item['accn'] == '2020' and item['end'] == '2019-12-31')]
        result = analyze(self.payload)
        self.assertIsNone(result['years'][1]['share_change'])
        self.assertIsNone(result['summary']['share_change'])
