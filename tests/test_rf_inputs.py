"""RF schedules and the deterministic DataFrame integration boundary."""

from contextlib import closing
from datetime import date, datetime
import importlib.util
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from services import rf_trade_script
from services.routine_catalog import RF_INPUT_ROUTINES, install_rf_catalog
from services.routine_schema import TABLES
from services.routines import RoutineService


class RFInputFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'rf.db'
        self.ai = Mock()
        self.now = datetime(2026, 11, 16, 8, 0, tzinfo=ZoneInfo('America/Sao_Paulo'))
        self.engine = RoutineService(self.db, ai_service=self.ai, clock=lambda: self.now)
        self.engine.ensure_schema()


class RFInputTests(RFInputFixture):
    def test_catalog_schedule_and_install_preserve_edits(self):
        expected = {'RF_POSITIONS': ('08:30', 'WEEKDAYS', None),
                    'RF_CASHFLOWS': ('08:30', 'WEEKLY', 0),
                    'RF_SECURITY_MASTER': ('08:30', 'WEEKLY', 0),
                    'RF_TRADES': ('09:00', 'WEEKDAYS', None)}
        for routine_id, *_ in RF_INPUT_ROUTINES:
            activity = self.engine.load_activity(routine_id, routine_id + ':INPUT')
            self.assertEqual(tuple(activity[key] for key in ('DEADLINE_TIME', 'RECURRENCE', 'WEEKDAY')), expected[routine_id])
        with self.engine.connection(immediate=True) as conn:
            conn.execute("UPDATE UGM_ROUTINE_ACTIVITIES SET NM_ACTIVITY='Custom RF' WHERE ID_ACTIVITY='RF_POSITIONS:INPUT'")
            install_rf_catalog(conn)
        self.engine.ensure_schema()
        self.assertEqual(self.engine.load_activity('RF_POSITIONS', 'RF_POSITIONS:INPUT')['NM_ACTIVITY'], 'Custom RF')

    def test_weekly_only_occurs_on_monday_and_daily_only_on_weekdays(self):
        for day, expected in [('2026-11-16', 4), ('2026-11-17', 2), ('2026-11-21', 0)]:
            rows = self.engine.get_daily_overview(day)['activities']
            rf = [row for row in rows if row['ID_ROUTINE'].startswith('RF_')]
            self.assertEqual(len(rf), expected)
        self.assertEqual(self.engine.get_routine_timeline('RF_CASHFLOWS', '2026-11-17'), [])

    def test_schedule_configuration_validates_weekly_day(self):
        with self.assertRaises(ValueError):
            self.engine.configure_activity_schedule('RF_CASHFLOWS', 'RF_CASHFLOWS:INPUT', recurrence='WEEKLY')
        self.engine.configure_activity_schedule('RF_CASHFLOWS', 'RF_CASHFLOWS:INPUT',
            recurrence='WEEKLY', weekday=2, deadline='08:30')
        self.assertEqual(self.engine.get_routine_timeline('RF_CASHFLOWS', '2026-11-16'), [])
        self.assertEqual(len(self.engine.get_routine_timeline('RF_CASHFLOWS', '2026-11-18')), 1)

    def test_missing_script_invalid_dates_and_chat_never_call_ai_or_complete(self):
        for start, end in [(None, None), ('bad', '2026-11-16'), ('2026-11-17', '2026-11-16')]:
            with self.assertRaises(ValueError):
                self.engine.run_rf_trade_import('Alice', start, end)
        with self.assertRaisesRegex(ValueError, 'configuradas'):
            self.engine.run_rf_trade_import('Alice', '2026-11-01', '2026-11-16')
        with self.assertRaisesRegex(ValueError, 'não usa IA'):
            self.engine.process_routine_message('RF_TRADES', 'Alice', 'Importar hoje', activity_id='RF_TRADES:INPUT')
        with self.assertRaises(ValueError):
            self.engine.complete_activity('RF_TRADES', 'RF_TRADES:INPUT', 'Alice')
        with self.assertRaises(ValueError):
            self.engine.prepare_action('RF_TRADES', 'Alice', 'save_quotes', {}, activity_id='RF_TRADES:INPUT')
        self.assertEqual(self.engine.load_routine_tools('RF_TRADES', 'RF_TRADES:INPUT'), [])
        self.assertEqual(self.engine.get_routine_executions('RF_TRADES'), [])
        self.ai.converse.assert_not_called()
        self.ai.extract.assert_not_called()

    def test_upgrade_preserves_existing_activities_history_indexes_and_foreign_keys(self):
        old_db = Path(self.temp.name) / 'old.db'
        old_ddl = TABLES['UGM_ROUTINE_ACTIVITIES'].replace("'WEEKDAYS','WEEKLY','MANUAL'", "'WEEKDAYS','MANUAL'")
        old_ddl = '\n'.join(line for line in old_ddl.splitlines() if not line.strip().startswith('WEEKDAY INTEGER'))
        old_ddl = old_ddl.replace(",\n        CHECK(RECURRENCE!='WEEKLY' OR WEEKDAY IS NOT NULL)", '')
        with closing(sqlite3.connect(old_db)) as conn, conn:
            for name, ddl in TABLES.items():
                conn.execute('CREATE TABLE ' + name + ' ' + (old_ddl if name == 'UGM_ROUTINE_ACTIVITIES' else ddl))
            conn.execute("INSERT INTO UGM_ROUTINES(ID_ROUTINE,NM_ROUTINE,LAYOUT_KEY) VALUES('CUSTOM','Custom','market_run')")
            conn.execute("INSERT INTO UGM_ROUTINE_ACTIVITIES(ID_ROUTINE,ID_ACTIVITY,NM_ACTIVITY,PROMPT_KEY) VALUES('CUSTOM','custom','Custom activity','CUSTOM')")
            conn.execute("CREATE INDEX custom_activity_index ON UGM_ROUTINE_ACTIVITIES(NM_ACTIVITY)")
            conn.execute("""INSERT INTO UGM_ROUTINE_EXECUTIONS(ID_EXECUTION,ID_ROUTINE,ID_ACTIVITY,DT_REF,USERNAME,NM_ACTION,TS_REQUEST,STATUS,INPUT_JSON)
                VALUES(7,'CUSTOM','custom','2026-11-16','Alice','custom','now','SUCCESS','{}')""")
        service = RoutineService(old_db, ai_service=self.ai)
        service.ensure_schema()
        service.ensure_schema()
        with closing(sqlite3.connect(old_db)) as conn:
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(conn.execute('SELECT ID_EXECUTION,ID_ACTIVITY FROM UGM_ROUTINE_EXECUTIONS').fetchall(), [(7, 'custom')])
            self.assertIsNotNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='custom_activity_index'").fetchone())
        self.assertEqual(service.load_activity('CUSTOM', 'custom')['NM_ACTIVITY'], 'Custom activity')
        self.assertEqual(len(service.list_activities('RF_CASHFLOWS')), 1)


@unittest.skipUnless(importlib.util.find_spec('pandas'), 'Requires pandas in the dashboard environment.')
class RFTradeExecutionTests(RFInputFixture):
    def setUp(self):
        super().setUp()
        import pandas as pd
        self.frame = pd.DataFrame([{'ID_TRADE': '001', 'DT_TRADE': '2026-11-16'}])
        self.patchers = [patch.object(rf_trade_script, 'SCRIPT_CONFIGURED', True),
                         patch.object(rf_trade_script, 'SQLITE_WRITER_CONFIGURED', True),
                         patch.object(rf_trade_script, 'read_trades', return_value=self.frame)]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.engine.connection(immediate=True) as conn:
            conn.execute('CREATE TABLE TEST_TRADES(ID_TRADE TEXT PRIMARY KEY)')

    def writer(self, conn, dataframe, **_context):
        conn.executemany('INSERT OR IGNORE INTO TEST_TRADES VALUES(?)', [(value,) for value in dataframe['ID_TRADE']])
        return {'inserted': len(dataframe)}

    def test_success_uses_python_dates_and_commits_data_with_completion_without_ai(self):
        with patch.object(rf_trade_script, 'write_trades', side_effect=self.writer):
            result = self.engine.run_rf_trade_import('Alice', '2026-11-01', '2026-11-16')
        self.assertEqual(result['STATUS'], 'SUCCESS')
        self.assertEqual(result['RESULT_JSON']['rows_read'], 1)
        self.assertEqual(result['FL_COMPLETES_ACTIVITY'], 1)
        rf_trade_script.read_trades.assert_called_once_with(date(2026, 11, 1), date(2026, 11, 16))
        with self.engine.connection() as conn:
            self.assertEqual(conn.execute('SELECT ID_TRADE FROM TEST_TRADES').fetchone()[0], '001')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM AI_REQUEST_LOG').fetchone()[0], 0)
        self.ai.converse.assert_not_called()
        self.ai.extract.assert_not_called()

    def test_failure_rolls_back_operational_changes_and_can_retry(self):
        def failing_writer(conn, dataframe, **context):
            self.writer(conn, dataframe, **context)
            raise ValueError('Invalid trade')
        with patch.object(rf_trade_script, 'write_trades', side_effect=failing_writer):
            result = self.engine.run_rf_trade_import('Alice', '2026-11-01', '2026-11-16')
        self.assertEqual(result['STATUS'], 'FAILED')
        self.assertEqual(result['FL_COMPLETES_ACTIVITY'], 0)
        with self.engine.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM TEST_TRADES').fetchone()[0], 0)
        with patch.object(rf_trade_script, 'write_trades', side_effect=self.writer):
            retry = self.engine.run_rf_trade_import('Alice', '2026-11-01', '2026-11-16')
        self.assertEqual(retry['STATUS'], 'SUCCESS')

    def test_wrong_output_empty_dataframe_and_repeated_imports(self):
        with patch.object(rf_trade_script, 'read_trades', return_value=[]), patch.object(rf_trade_script, 'write_trades') as writer:
            result = self.engine.run_rf_trade_import('Alice', '2026-11-01', '2026-11-16')
            self.assertEqual(result['STATUS'], 'FAILED')
            writer.assert_not_called()
        with patch.object(rf_trade_script, 'read_trades', return_value=self.frame.iloc[:0]), patch.object(rf_trade_script, 'write_trades') as writer:
            result = self.engine.run_rf_trade_import('Alice', '2026-11-01', '2026-11-16')
            self.assertEqual(result['STATUS'], 'SUCCESS')
            self.assertEqual(result['FL_COMPLETES_ACTIVITY'], 0)
            writer.assert_not_called()
        with patch.object(rf_trade_script, 'write_trades', side_effect=self.writer):
            self.engine.run_rf_trade_import('Alice', '2026-11-01', '2026-11-16')
            self.engine.run_rf_trade_import('Alice', '2026-11-01', '2026-11-16')
        with self.engine.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM UGM_ROUTINE_EXECUTIONS WHERE FL_COMPLETES_ACTIVITY=1").fetchone()[0], 1)

    def test_another_running_import_blocks_a_second_reader(self):
        with self.engine.connection(immediate=True) as conn:
            conn.execute("""INSERT INTO UGM_ROUTINE_EXECUTIONS(ID_ROUTINE,ID_ACTIVITY,DT_REF,USERNAME,NM_ACTION,TS_REQUEST,STATUS,INPUT_JSON)
                VALUES('RF_TRADES','RF_TRADES:INPUT','2026-11-16','Bob','import_rf_trades','now','EXECUTING','{}')""")
        with self.assertRaisesRegex(ValueError, 'andamento'):
            self.engine.run_rf_trade_import('Alice', '2026-11-01', '2026-11-16')
        rf_trade_script.read_trades.assert_not_called()
