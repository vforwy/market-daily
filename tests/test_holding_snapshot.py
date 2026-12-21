import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from holding_snapshot import validate_holdings, _write, require_preserved_holding_history
from holding_fixture import make_holdings


class HoldingArchiveContractTest(unittest.TestCase):
    def test_verified_dce_non_disclosure_does_not_block_current_market(self):
        import shutil
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'archive'
            other = Path(folder) / 'dce'
            summary = make_holdings(root, ['RB'], '2026-12-18')
            make_holdings(other, ['BZ'], '2026-12-18', '2026-12-14', exchange='DCE')
            shutil.copytree(other / 'BZ', root / 'BZ')
            index = json.loads((root / 'index.json').read_text())
            index['varieties'].update(json.loads((other / 'index.json').read_text())['varieties'])
            summary['varieties'] = 2
            _write(root, 'index.json', index)
            self.assertEqual(validate_holdings(root, summary, ['RB', 'BZ'], '2026-12-18')['coverage']['missingVarieties'], ['BZ'])
            index['nonDisclosure'] = {'BZ': {'reason': 'dce_below_disclosure_threshold', 'date': '2026-12-18',
                                             'maxOpenInterest': 18630, 'contractCount': 12}}
            _write(root, 'index.json', index)
            report = validate_holdings(root, summary, ['RB', 'BZ'], '2026-12-18')
            self.assertEqual(report['coverage']['status'], 'ok')
            self.assertEqual(report['coverage']['missingVarieties'], [])
            index['nonDisclosure']['BZ']['maxOpenInterest'] = 20000
            _write(root, 'index.json', index)
            with self.assertRaisesRegex(ValueError, 'threshold'):
                validate_holdings(root, summary, ['RB', 'BZ'], '2026-12-18')

    def test_current_and_previous_day_holdings_remain_separate_from_quote_date(self):
        for holding, status in [('2026-11-04', 'ok'), ('2026-11-03', 'partial')]:
            with self.subTest(holding=holding), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                summary = make_holdings(root, ['BU'], '2026-11-04', holding)
                report = validate_holdings(root, summary, ['BU'], '2026-11-04')
                self.assertEqual(report['coverage']['status'], status)
                self.assertEqual(report['memberRows'], 2)
                if status == 'partial':
                    board = json.loads((root / 'BU/board.json').read_text())
                    self.assertIsNone(board['topN']['5']['combined']['longSum'][-1])

    def test_changed_body_without_manifest_update_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); summary = make_holdings(root, ['BU'], '2026-11-04')
            with (root / 'BU/board.json').open('a') as stream: stream.write(' ')
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                validate_holdings(root, summary, ['BU'], '2026-11-04')

    def test_missing_scope_and_path_escape_are_rejected(self):
        for mutation in ('missing', 'escape'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as folder:
                root = Path(folder); summary = make_holdings(root, ['BU'], '2026-11-04')
                if mutation == 'missing': (root / 'BU/members/BU.json').unlink()
                else:
                    index = json.loads((root / 'index.json').read_text())
                    index['varieties']['BU']['file'] = '../outside.json'
                    _write(root, 'index.json', index)
                with self.assertRaises(ValueError): validate_holdings(root, summary, ['BU'], '2026-11-04')

    def test_invalid_member_indices_are_rejected_even_with_a_valid_hash(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); summary = make_holdings(root, ['BU'], '2026-11-04')
            member = json.loads((root / 'BU/members/BU.json').read_text())
            member['rows'][0][0] = 99
            ref = _write(root, 'BU/members/BU.json', member)
            index = json.loads((root / 'index.json').read_text())
            index['varieties']['BU']['members']['BU'] = ref
            _write(root, 'index.json', index)
            with self.assertRaisesRegex(ValueError, 'member index'):
                validate_holdings(root, summary, ['BU'], '2026-11-04')


class HoldingHistoryPreservationTest(unittest.TestCase):
    def test_newer_latest_date_cannot_hide_missing_published_history(self):
        with tempfile.TemporaryDirectory() as folder:
            old, new = Path(folder) / "old", Path(folder) / "new"
            make_holdings(old, ["BU"], "2026-11-04", "2026-11-03")
            make_holdings(new, ["BU"], "2026-11-05", "2026-11-05")
            with self.assertRaisesRegex(ValueError, "history would be removed"):
                require_preserved_holding_history(old, new)

    def test_unchanged_history_and_first_export_are_allowed(self):
        with tempfile.TemporaryDirectory() as folder:
            old, new = Path(folder) / "old", Path(folder) / "new"
            make_holdings(old, ["BU"], "2026-11-04")
            make_holdings(new, ["BU"], "2026-11-04")
            require_preserved_holding_history(old, new)
            require_preserved_holding_history(Path(folder) / "absent", new)

    def test_contract_history_is_preserved_when_product_totals_still_exist(self):
        with tempfile.TemporaryDirectory() as folder:
            old, new = Path(folder) / "old", Path(folder) / "new"
            make_holdings(old, ["BU"], "2026-11-04")
            make_holdings(new, ["BU"], "2026-11-04")
            index = json.loads((new / "index.json").read_text())
            del index["varieties"]["BU"]["members"]["BU2611.SHF"]
            _write(new, "index.json", index)
            with self.assertRaisesRegex(ValueError, "BU/BU2611.SHF"):
                require_preserved_holding_history(old, new)
