import csv
from datetime import date, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from shock_bots.execution import paper_quote
from shock_bots.replay import BOTS, run
from shock_bots.synthetic import generate, session


class ReplayTests(TestCase):
    def test_all_bots_carry_an_independent_wallet_and_report_no_trade(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, output = root/'data', root/'report'
            generate(source, ('uptrend', 'missing_greeks'), seed=10000, first_date=date(2037,1,5))
            summary = run(source, output, 25000)
            self.assertEqual(tuple(row['bot'] for row in summary), BOTS)
            with (output/'sessions.csv').open(encoding='utf8', newline='') as stream:
                days = list(csv.DictReader(stream))
            for bot in BOTS:
                first, second = [day for day in days if day['bot'] == bot]
                self.assertEqual(float(first['opening']), 25000)
                self.assertEqual(second['opening'], first['closing_realized'])
                self.assertEqual(second['outcome'], 'no_trade')
                self.assertGreater(int(first['winning_trades']), 0)

    def test_hash_failure_does_not_create_a_report(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, output = root/'data', root/'report'
            generate(source, ('wide_spread',), seed=10000, first_date=date(2037,1,5))
            manifest = source/'days.json'
            data = json.loads(manifest.read_text(encoding='utf8'))
            data[0]['sha256'] = '0'*64
            manifest.write_text(json.dumps(data), encoding='utf8')
            with self.assertRaisesRegex(ValueError, 'hash or length mismatch'):
                run(source, output, 25000)
            self.assertFalse(output.exists())

    def test_quotes_with_insufficient_depth_or_stale_timestamps_cannot_fill(self):
        from datetime import datetime
        frame = next(session('uptrend', 10000, date(2037,1,5)))
        now = datetime.fromisoformat(frame['timestamp'])
        quote = frame['options'][0]
        self.assertIsNotNone(paper_quote(quote, 'buy', now, greeks=True))
        self.assertIsNone(paper_quote(quote, 'sell', now+timedelta(seconds=6)))
        self.assertIsNone(paper_quote({**quote,'bid_qty':64}, 'sell', now))
