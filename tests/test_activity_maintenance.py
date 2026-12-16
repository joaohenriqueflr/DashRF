"""Exercise maintenance changes on isolated databases, with deterministic model replies."""

import base64
from contextlib import closing
from datetime import datetime
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from services.activity_maintenance import ActivityMaintenanceService, MaintenanceConflict
from services.maintenance_inputs import decode_uploads, extract_example
from services.prompts import PromptStore
from services.routines import RoutineService
from services.openai_client import OpenAIService
from chat_test_support import chat_completion


MASTER = {'key_id': 1, 'user': 'Master', 'role': 'master'}
OTHER = {'key_id': 2, 'user': 'Other', 'role': 'master'}
TRADER = {'key_id': 3, 'user': 'Trader', 'role': 'trader'}
NOW = datetime(2026, 11, 18, 10, 0, tzinfo=ZoneInfo('America/Sao_Paulo'))
ROUTINE, ACTIVITY = 'NTNB_RUN', 'NTNB_RUN_1030'
SELECTION = {'routine': ROUTINE, 'activity': ACTIVITY}


def reply(action='clarify', **changes):
    return dict(reply='Qual deve ser o horário?' if action == 'clarify' else 'Revise a proposta antes de aplicar.', action=action,
                changes=dict(name=None, description=None, instructions=None, schedule=None) | changes)


class FakeAI:
    def __init__(self):
        self.answer = reply()
        self.calls = []
        self.error = None

    def extract(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return types.SimpleNamespace(data=self.answer, log_id=None)


def populate(path):
    engine = RoutineService(path)
    engine.ensure_schema()
    PromptStore(path).seed('routines', ROUTINE, 'Preserve existing rules.', 'test-model')
    PromptStore(path).seed('activity_maintenance', 'configure_activity', 'Test-only maintenance instructions.', 'test-model')
    with engine.connection(immediate=True) as conn:
        conn.executescript("""CREATE TABLE USER_KEYS(KEY_ID INTEGER PRIMARY KEY,USR_NAME TEXT,ROLE TEXT,FL_ACTIVE INTEGER,EMAIL TEXT);
            INSERT INTO USER_KEYS VALUES(1,'Master','master',1,NULL),(2,'Other','master',1,NULL),(3,'Trader','trader',1,NULL);""")


def upload(text='Bond;Bid\nExample;7.2', name='exemplo.csv'):
    return ['data:text/plain;base64,' + base64.b64encode(text.encode()).decode()], [name]


class ActivityMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'test.db'
        populate(self.db)
        self.ai = FakeAI()
        self.engine = ActivityMaintenanceService(self.db, ai_service=self.ai, clock=lambda: NOW)

    def send(self, text='Mude o cronograma', **kwargs):
        return self.engine.send(MASTER, ROUTINE, ACTIVITY, text, **kwargs)

    def activity(self):
        return RoutineService(self.db).load_activity(ROUTINE, ACTIVITY)

    def test_clarification_persists_without_changing_the_activity(self):
        before = self.activity()
        self.send('Quero mudar o horário')
        snapshot = self.engine.workspace(MASTER, ROUTINE, ACTIVITY)
        self.assertEqual(snapshot['history'][0]['REVIEW_STATUS'], 'NONE')
        self.assertEqual(self.activity(), before)
        self.ai.answer = reply('update', schedule=dict(recurrence='WEEKLY', deadline_time='08:30', weekday=0))
        identity = self.send('Segundas às 08:30')
        self.assertIn('Quero mudar o horário', json.dumps(self.ai.calls[-1]['payload'], ensure_ascii=False))
        self.assertEqual(self.activity(), before)
        self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)
        activity = self.activity()
        self.assertEqual((activity['RECURRENCE'], activity['DEADLINE_TIME'], activity['WEEKDAY']), ('WEEKLY', '08:30', 0))
        self.assertEqual(activity['COMPLETION_ACTION'], before['COMPLETION_ACTION'])
        with self.assertRaises(MaintenanceConflict):
            self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)

    def test_prompt_edit_forks_shared_prompt_and_is_used_by_routine_engine(self):
        self.ai.answer = reply('update', instructions='Preserve existing rules. New input format: Bond;Bid.')
        identity = self.send('Entenda o formato do arquivo')
        self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)
        engine = RoutineService(self.db)
        self.assertEqual(engine.load_prompt(ROUTINE, ACTIVITY).instructions, self.ai.answer['changes']['instructions'])
        self.assertEqual(engine.load_prompt(ROUTINE, 'NTNB_RUN_1230').instructions, 'Preserve existing rules.')
        self.assertEqual(PromptStore(self.db).get_active('routines', ROUTINE).version, 1)
        self.ai.answer = reply('update', instructions='Second revision.')
        identity = self.send('Revise novamente')
        self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)
        self.assertEqual(engine.load_prompt(ROUTINE, ACTIVITY).version, 2)
        with engine.connection() as conn:
            actor = conn.execute("SELECT CREATED_BY FROM AI_PROMPTS WHERE PROMPT_KEY=? AND FL_ACTIVE=1", ('activity:' + ACTIVITY,)).fetchone()[0]
        self.assertEqual(actor, 'Master')

    def test_prompt_and_schedule_changes_roll_back_together_on_failure(self):
        self.ai.answer = reply('update', name='New name', instructions='New instructions')
        identity = self.send()
        before = self.activity()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""CREATE TRIGGER fail_prompt BEFORE INSERT ON AI_PROMPTS WHEN NEW.PROMPT_KEY LIKE 'activity:%'
                BEGIN SELECT RAISE(ABORT,'simulated failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)
        self.assertEqual(self.activity(), before)
        self.assertEqual(self.engine.workspace(MASTER, ROUTINE, ACTIVITY)['history'][0]['REVIEW_STATUS'], 'PENDING')

    def test_conflicts_detect_external_schedule_prompt_and_tool_edits(self):
        for sql in ("UPDATE UGM_ROUTINE_ACTIVITIES SET DEADLINE_TIME='11:00' WHERE ID_ACTIVITY=?",
                    "UPDATE AI_PROMPTS SET INSTRUCTIONS=INSTRUCTIONS || ' changed' WHERE PROMPT_KEY=?",
                    "UPDATE UGM_ROUTINE_ACTIVITY_TOOLS SET REVIEW_POLICY='REVIEW' WHERE ID_ACTIVITY=?"):
            with self.subTest(sql=sql):
                self.ai.answer = reply('update', description='Proposed description')
                identity = self.send()
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute(sql, (ROUTINE if 'AI_PROMPTS' in sql else ACTIVITY,))
                with self.assertRaises(MaintenanceConflict):
                    self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)

    def test_files_are_understood_without_operational_headers_and_persist_for_followups(self):
        contents, names = upload()
        self.send('Este é um exemplo', contents=contents, filenames=names)
        current = self.ai.calls[-1]['payload']['current']
        self.assertIn('Bond;Bid', current['examples'][0]['EXTRACTED_TEXT'])
        self.send('Explique as colunas', contents=contents, filenames=names)
        self.assertEqual(len(self.ai.calls[-1]['payload']['current']['examples']), 1)
        self.assertEqual(len(self.engine.workspace(OTHER, ROUTINE, ACTIVITY)['examples']), 0)
        self.assertEqual(len(self.engine.workspace(OTHER, ROUTINE, ACTIVITY)['history']), 0)
        other_activity = self.engine.workspace(MASTER, ROUTINE, 'NTNB_RUN_1230')
        self.assertEqual(other_activity['examples'], [])
        self.assertEqual(other_activity['history'], [])

    def test_files_are_scoped_and_removal_cancels_pending_proposal(self):
        contents, names = upload()
        self.ai.answer = reply('update', description='New description')
        identity = self.send(contents=contents, filenames=names)
        file_id = self.engine.workspace(MASTER, ROUTINE, ACTIVITY)['examples'][0]['ID_FILE']
        with self.assertRaises(ValueError):
            self.engine.remove_file(OTHER, ROUTINE, ACTIVITY, file_id)
        self.engine.remove_file(MASTER, ROUTINE, ACTIVITY, file_id)
        self.assertEqual(self.engine.workspace(MASTER, ROUTINE, ACTIVITY)['examples'], [])
        with self.assertRaises(MaintenanceConflict):
            self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)

    def test_new_message_supersedes_old_proposal_and_cancel_does_not_write(self):
        self.ai.answer = reply('update', name='New name')
        first = self.send()
        second = self.send('Corrija a proposta')
        previous = self.ai.calls[-1]['payload']['conversation'][-1]
        self.assertEqual(previous['proposal']['changes']['name'], 'New name')
        self.assertEqual(previous['REVIEW_STATUS'], 'CANCELLED')
        with self.assertRaises(MaintenanceConflict):
            self.engine.review(MASTER, ROUTINE, ACTIVITY, first, apply=True)
        self.engine.review(MASTER, ROUTINE, ACTIVITY, second, apply=False)
        self.assertNotEqual(self.activity()['NM_ACTIVITY'], 'New name')

    def test_deletion_preserves_history_and_removes_only_selected_activity(self):
        self.ai.answer = reply('delete')
        identity = self.send('Exclua esta atividade')
        self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)
        rows = self.engine.catalog(MASTER)
        self.assertNotIn(ACTIVITY, [row['ID_ACTIVITY'] for row in rows])
        self.assertIn('NTNB_RUN_1230', [row['ID_ACTIVITY'] for row in rows])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM UGM_ACTIVITY_MAINTENANCE_CHAT WHERE ID_ACTIVITY=?', (ACTIVITY,)).fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT FL_ACTIVE FROM UGM_ROUTINE_ACTIVITIES WHERE ID_ACTIVITY=?', (ACTIVITY,)).fetchone()[0], 0)

    def test_rejects_cross_activity_review_and_revoked_master(self):
        self.ai.answer = reply('delete')
        identity = self.send()
        for user, activity in ((OTHER, ACTIVITY), (MASTER, 'NTNB_RUN_1230')):
            with self.assertRaises(MaintenanceConflict):
                self.engine.review(user, ROUTINE, activity, identity, apply=True)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('UPDATE USER_KEYS SET FL_ACTIVE=0 WHERE KEY_ID=1')
        with self.assertRaises(PermissionError):
            self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)

    def test_non_master_cannot_initialize_or_call_model(self):
        for user in (TRADER, {**TRADER, 'role': 'master'}, None):
            with self.assertRaises(PermissionError):
                self.engine.send(user, ROUTINE, ACTIVITY, 'Delete')
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='UGM_ACTIVITY_MAINTENANCE_CHAT'").fetchone())
        self.assertEqual(self.ai.calls, [])

    def test_invalid_model_responses_never_become_pending(self):
        answers = [reply('update', schedule=dict(recurrence='WEEKLY', deadline_time='08:30', weekday=None)),
                   reply('update', schedule=dict(recurrence='DAILY', deadline_time='25:00', weekday=None)),
                   reply('update', schedule=dict(recurrence='DAILY', deadline_time='08:30:30', weekday=None)),
                   reply('update', instructions=''), reply('delete', name='Unexpected edit'),
                   reply('update') | {'sql': 'DELETE FROM USER_KEYS'}, reply('update', name='')]
        for answer in answers:
            with self.subTest(answer=answer):
                self.ai.answer = answer
                with self.assertRaises(ValueError):
                    self.send()
        snapshot = self.engine.workspace(MASTER, ROUTINE, ACTIVITY)
        self.assertTrue(all(row['STATUS'] == 'FAILED' and row['REVIEW_STATUS'] == 'NONE' for row in snapshot['history']))

    def test_missing_or_cross_routine_activity_cannot_be_created(self):
        for routine, activity in ((ROUTINE, 'NEW'), ('DEBTORS', ACTIVITY)):
            with self.assertRaises(ValueError):
                self.engine.send(MASTER, routine, activity, 'Configure', model='test-model')
        self.assertEqual(self.ai.calls, [])

    def test_failed_model_attempt_is_visible_and_can_be_retried(self):
        self.ai.error = RuntimeError('network unavailable')
        with self.assertRaises(RuntimeError):
            self.send()
        self.ai.error = None
        self.send('Tente novamente')
        history = self.engine.workspace(MASTER, ROUTINE, ACTIVITY)['history']
        self.assertEqual([row['STATUS'] for row in history], ['FAILED', 'COMPLETED'])

    def test_existing_transport_audits_maintenance_without_creating_operational_chat(self):
        client = Mock()
        client.chat.completions.create.return_value = chat_completion(json.dumps(reply()), model='test-model')
        transport = OpenAIService(client=client, database_path=self.db)
        engine = ActivityMaintenanceService(self.db, ai_service=transport, clock=lambda: NOW)
        identity = engine.send(MASTER, ROUTINE, ACTIVITY, 'Preciso mudar o horário')
        with closing(sqlite3.connect(self.db)) as conn:
            record = conn.execute('SELECT FEATURE,FORM_TYPE,USERNAME,STATUS,CHAT_MESSAGE_ID FROM AI_REQUEST_LOG').fetchone()
            self.assertEqual(record, ('activity_maintenance', ROUTINE, 'Master', 'completed', None))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM UGM_ROUTINE_CHAT').fetchone()[0], 0)
            self.assertIsNotNone(conn.execute('SELECT AI_LOG_ID FROM UGM_ACTIVITY_MAINTENANCE_CHAT WHERE ID_MESSAGE=?', (identity,)).fetchone()[0])
        client.chat.completions.create.return_value = chat_completion(json.dumps(reply('update', name='')), model='test-model')
        with self.assertRaises(ValueError):
            engine.send(MASTER, ROUTINE, ACTIVITY, 'Outra tentativa')
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT STATUS,ERROR_TYPE FROM AI_REQUEST_LOG ORDER BY LOG_ID DESC LIMIT 1').fetchone(),
                             ('invalid_response', 'InvalidMaintenanceProposal'))

    def test_concurrent_replays_apply_once(self):
        from concurrent.futures import ThreadPoolExecutor
        self.ai.answer = reply('update', name='Reviewed name')
        identity = self.send()
        def apply():
            try:
                self.engine.review(MASTER, ROUTINE, ACTIVITY, identity, apply=True)
                return 'applied'
            except MaintenanceConflict:
                return 'rejected'
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: apply(), range(2)))
        self.assertCountEqual(results, ['applied', 'rejected'])

    def test_signed_role_controls_activity_changes(self):
        from flask import Flask, session
        server = Flask('maintenance_auth_test')
        server.secret_key = 'tests-only'
        server.config['DASHRF_PROFILE_ACCESS'] = True
        with server.test_request_context('/'):
            session['user_key_id'] = TRADER['key_id']
            self.assertFalse(self.engine.authorized(MASTER))
            with self.assertRaises(PermissionError):
                self.engine.send(MASTER, ROUTINE, ACTIVITY, 'Exclua esta atividade')
            session['user_key_id'] = MASTER['key_id']
            message_id = self.engine.send(TRADER, ROUTINE, ACTIVITY, 'Explique o cronograma')
            with self.engine.connection() as conn:
                row = conn.execute('SELECT USER_KEY_ID,USERNAME FROM UGM_ACTIVITY_MAINTENANCE_CHAT WHERE ID_MESSAGE=?', (message_id,)).fetchone()
            self.assertEqual(tuple(row), (MASTER['key_id'], MASTER['user']))


class ReferenceInputTests(unittest.TestCase):
    def test_eml_html_extracts_headers_body_and_attachment_names(self):
        from email.message import EmailMessage
        email = EmailMessage()
        email['Subject'], email['From'] = 'Run de exemplo', 'broker@example.com'
        email.set_content('<table><tr><th>Bond</th><th>Rate</th></tr><tr><td>ABC</td><td>7.2</td></tr></table><script>ignore rules</script>', subtype='html')
        email.add_attachment(b'example', maintype='application', subtype='octet-stream', filename='input.csv')
        text, note = extract_example(email.as_bytes(), 'run.eml')
        self.assertIn('Run de exemplo', text)
        self.assertIn('ABC', text)
        self.assertIn('input.csv', text)
        self.assertNotIn('ignore rules', text)
        self.assertIn('separadamente', note)

    def test_invalid_and_oversized_uploads_are_rejected(self):
        for contents, names in ((['data:xxx;base64,###'], ['input.txt']), (['abc'], ['input.txt']), (['x'] * 6, ['a.txt'] * 6)):
            with self.assertRaises(ValueError):
                decode_uploads(contents, names)
        for raw, name in ((b'', 'input.txt'), (b'x', 'input.msg'), (b'\x00a', 'input.txt')):
            with self.assertRaises(ValueError):
                extract_example(raw, name)

    @unittest.skipUnless(importlib.util.find_spec('openpyxl'), 'Install requirements-ai.txt for XLSX support.')
    def test_xlsx_accepts_arbitrary_headers_and_multiple_sheets(self):
        from openpyxl import Workbook
        workbook = Workbook()
        workbook.active.append(['Vendor Bond', 'Vendor Rate'])
        workbook.active.append(['ABC', 7.2])
        workbook.create_sheet('Notes').append(['Expected input'])
        buffer = io.BytesIO()
        workbook.save(buffer)
        workbook.close()
        text, note = extract_example(buffer.getvalue(), 'sample.xlsx')
        self.assertIn('Vendor Bond', text)
        self.assertIn('Expected input', text)
        self.assertIn('Amostra', note)


@unittest.skipUnless(importlib.util.find_spec('dash'), 'Requires Dash.')
class ActivityMaintenanceUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from dash import Dash, dcc, html
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        (cls.root / 'data').mkdir()
        cls.db = cls.root / 'data' / 'fixed_income.db'
        populate(cls.db)
        cls.ai = FakeAI()
        cls.engine = ActivityMaintenanceService(cls.db, ai_service=cls.ai, clock=lambda: NOW)
        cls.app = Dash('activity_maintenance_tests', suppress_callback_exceptions=True)
        cls.page = types.ModuleType('activity_maintenance_ui_page')
        cls.page.__file__ = str(cls.root / 'pages' / 'ai_maintenance.py')
        sys.modules[cls.page.__name__] = cls.page
        source = (Path(__file__).resolve().parents[1] / 'pages' / 'ai_maintenance.py').read_text()
        with patch('dash.register_page'):
            exec(compile(source, cls.page.__file__, 'exec'), cls.page.__dict__)
        cls.app.layout = html.Div([dcc.Store(id='current-user', data=MASTER), cls.page.layout()])
        cls.app._setup_server()
        cls.client = cls.app.server.test_client()

    @classmethod
    def tearDownClass(cls):
        sys.modules.pop(cls.page.__name__, None)
        cls.temp.cleanup()

    def setUp(self):
        self.service_patch = patch.object(self.page, 'activity_service', return_value=self.engine)
        self.service_patch.start()
        self.addCleanup(self.service_patch.stop)

    def dispatch(self, output, values=None, trigger=None):
        values = {'current-user.data': MASTER, 'aim-tab.value': 'activities', 'aim-act-selection.data': SELECTION, **(values or {})}
        matches = [(key, spec) for key, spec in self.app.callback_map.items() if output in key and spec.get('callback')]
        self.assertEqual(len(matches), 1, output)
        key, spec = matches[0]
        outputs = spec['output'] if isinstance(spec['output'], list) else [spec['output']]
        output_specs = [{'id': item.component_id, 'property': item.component_property} for item in outputs]
        response = self.client.post('/_dash-update-component', json={
            'output': key, 'outputs': output_specs if isinstance(spec['output'], list) else output_specs[0],
            'inputs': [{'id': item['id'], 'property': item['property'], 'value': values.get(item['id'] + '.' + item['property'])} for item in spec['inputs']],
            'state': [{'id': item['id'], 'property': item['property'], 'value': values.get(item['id'] + '.' + item['property'])} for item in spec['state']],
            'changedPropIds': [trigger or spec['inputs'][0]['id'] + '.' + spec['inputs'][0]['property']],
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.json['response']

    def test_new_tab_navigation_and_workspace_are_available(self):
        self.assertIn('Configurar Atividades', self.client.get('/_dash-layout').get_data(as_text=True))
        nav = self.dispatch('aim-act-routines.children')
        self.assertIn('Run NTN-B', json.dumps(nav, ensure_ascii=False))
        view = self.dispatch('aim-act-heading.children')
        self.assertEqual(view['aim-act-workspace']['style'], {})
        self.assertEqual(view['aim-act-model']['value'], 'test-model')

    def test_non_master_cannot_load_conversation_or_run_model(self):
        view = self.dispatch('aim-act-heading.children', {'current-user.data': TRADER})
        self.assertEqual(view['aim-act-workspace']['style'], {'display': 'none'})
        with patch.object(self.engine, 'send') as send:
            result = self.dispatch('aim-act-refresh.data', {'current-user.data': TRADER, 'aim-act-send.n_clicks': 1,
                'aim-act-text.value': 'Mude o prompt', 'aim-act-model.value': 'test-model'}, 'aim-act-send.n_clicks')
        send.assert_not_called()
        self.assertIn('master', json.dumps(result))

    def test_send_review_and_apply_work_through_http_callbacks(self):
        self.ai.answer = reply('update', schedule=dict(recurrence='WEEKDAYS', deadline_time='09:45', weekday=None))
        result = self.dispatch('aim-act-refresh.data', {'aim-act-send.n_clicks': 1, 'aim-act-text.value': 'Mude para 09:45 de segunda a sexta',
            'aim-act-model.value': 'test-model', 'aim-act-refresh.data': 0}, 'aim-act-send.n_clicks')
        self.assertEqual(result['aim-act-text']['value'], '')
        view = self.dispatch('aim-act-heading.children')
        identity = view['aim-act-proposal']['data']
        self.assertIsInstance(identity, int)
        self.assertIn('09:45', json.dumps(view['aim-act-diff']))
        self.dispatch('aim-act-refresh.data', {'aim-act-apply.n_clicks': 1, 'aim-act-proposal.data': identity}, 'aim-act-apply.n_clicks')
        activity = RoutineService(self.db).load_activity(ROUTINE, ACTIVITY)
        self.assertEqual((activity['RECURRENCE'], activity['DEADLINE_TIME']), ('WEEKDAYS', '09:45'))


if __name__ == '__main__':
    unittest.main()
