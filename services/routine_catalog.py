"""Initial import workspaces; explicit installation preserves existing history.

Business column mappings and persistence contracts will be defined separately.
The shared presentation and mock status can later be changed per activity.
"""

IMPORT_ACTIVITIES = {
    'NTNF_RUN': [
        ('NTNF_CASADAS', 'Importar Casadas', None, '09:30'),
        ('NTNF_DI_QUOTES', 'Importar Cotação DI', None, '10:30'),
    ],
    'BANK_RUN': [
        ('BANK_C6', 'Importar C6', 'C6', None),
        ('BANK_CAIXA', 'Importar Caixa', 'Caixa', None),
        ('BANK_RABOBANK', 'Importar Rabobank', 'Rabobank', None),
        ('BANK_BOCOM_BBM', 'Importar Bocom BBM', 'Bocom BBM', None),
        ('BANK_BTG', 'Importar BTG', 'BTG', None),
        ('BANK_ABC', 'Importar ABC', 'ABC', None),
        ('BANK_DAYCOVAL', 'Importar Daycoval', 'Daycoval', None),
        ('BANK_BV', 'Importar BV', 'BV', None),
    ],
    'CREDIT_RUN': [
        ('CREDIT_XBRIDGE', 'Importar xBridge', 'xBridge', None),
        ('CREDIT_SANTANDER', 'Importar Santander', 'Santander', None),
        ('CREDIT_BGC', 'Importar BGC', 'BGC', None),
        ('CREDIT_ATIVA', 'Importar Ativa', 'Ativa', None),
        ('CREDIT_INTER', 'Importar Inter', 'Inter', None),
    ],
}


RF_INPUT_ROUTINES = (
    ('RF_POSITIONS', 'Input Posições RF', '08:30', 'WEEKDAYS', None, 'FIXED_INCOME_PORTFOLIO_POSITION'),
    ('RF_CASHFLOWS', 'Input Fluxos RF', '08:30', 'WEEKLY', 0, 'FIXED_INCOME_SCHEDULE'),
    ('RF_SECURITY_MASTER', 'Input Cadastro RF', '08:30', 'WEEKLY', 0, 'FIXED_INCOME_SECURITY_CLASSIFICATION'),
    ('RF_TRADES', 'Input Negócios RF', '09:00', 'WEEKDAYS', None, None),
)


def install_rf_catalog(conn):
    """Install RF input workspaces without overwriting local customizations."""
    from services.routine_schema import activity_values

    for order, (routine_id, name, deadline, recurrence, weekday, target) in enumerate(RF_INPUT_ROUTINES, 30):
        scripted = routine_id == 'RF_TRADES'
        description = ('Leitura de CSVs por script Python, com datas inicial e final e retorno em DataFrame.' if scripted else
                       'Receber Excel, selecionar colunas úteis, validar e revisar antes da gravação.')
        conn.execute("""INSERT OR IGNORE INTO UGM_ROUTINES
            (ID_ROUTINE,NM_ROUTINE,DS_ROUTINE,NM_GROUP,LAYOUT_KEY,DISPLAY_ORDER)
            VALUES(?,?,?,'Operations',?,?)""", (routine_id, name, description, 'python_dataframe' if scripted else 'excel_input', order))
        options = dict(presentation='python_dataframe' if scripted else 'excel_input',
            implementation_status='pending_script' if scripted else 'mock', target_table=target,
            import_mode_required=routine_id in ('RF_POSITIONS', 'RF_CASHFLOWS'))
        values = dict(ID_ACTIVITY=routine_id + ':INPUT', ID_ROUTINE=routine_id, NM_ACTIVITY=name,
            DS_ACTIVITY=description, PROMPT_KEY=routine_id, DEADLINE_TIME=deadline,
            RECURRENCE=recurrence, WEEKDAY=weekday, DISPLAY_ORDER=0, **activity_values(options))
        fields = ','.join(values)
        conn.execute(f"INSERT OR IGNORE INTO UGM_ROUTINE_ACTIVITIES({fields}) VALUES({','.join('?' for _ in values)})", tuple(values.values()))


def install_import_catalog(conn):
    """Add missing definitions once, archive superseded defaults, never delete logs.

    Called for a fresh database or explicitly to install this catalogue into an
    existing project. Normal startup does not restore user-edited definitions.
    """
    from services.routine_schema import activity_values

    conn.execute("""INSERT OR IGNORE INTO UGM_ROUTINES
        (ID_ROUTINE,NM_ROUTINE,DS_ROUTINE,NM_GROUP,LAYOUT_KEY,DISPLAY_ORDER)
        VALUES('BANK_RUN','Run Bancários','Importação e revisão das tabelas de instituições bancárias.',
            'Market Data','market_run',25)""")
    for routine_id, before, after in (
        ('NTNF_RUN', 'Spreads XP e composição determinística com a curva DI.', 'Importação de Casadas e de Cotação DI, com revisão e confirmação.'),
        ('CREDIT_RUN', 'Runs Santander, Ativa, BGC e xBridge.', 'Importações xBridge, Santander, BGC, Ativa e Inter.'),
    ):
        conn.execute('UPDATE UGM_ROUTINES SET DS_ROUTINE=? WHERE ID_ROUTINE=? AND DS_ROUTINE=?', (after, routine_id, before))
    for routine_id, activities in IMPORT_ACTIVITIES.items():
        if not conn.execute('SELECT 1 FROM UGM_ROUTINES WHERE ID_ROUTINE=?', (routine_id,)).fetchone():
            continue
        # Preserve defaults and their historical references, outside the menu.
        conn.execute('UPDATE UGM_ROUTINE_ACTIVITIES SET FL_ACTIVE=0 WHERE ID_ROUTINE=? AND ID_ACTIVITY=?',
                     (routine_id, routine_id + ':DEFAULT'))
        for order, (activity_id, name, source, deadline) in enumerate(activities):
            description = 'Receber tabela, interpretar os dados e preparar a revisão para confirmação. Formato e gravação serão definidos na próxima etapa.'
            if activity_id == 'NTNF_DI_QUOTES':
                description += ' Pode ser repetida ao longo do dia, substituindo a cotação anterior após confirmação.'
            values = dict(ID_ACTIVITY=activity_id, ID_ROUTINE=routine_id, NM_ACTIVITY=name,
                DS_ACTIVITY=description, PROMPT_KEY=activity_id, DISPLAY_ORDER=order,
                DEADLINE_TIME=deadline, RECURRENCE='DAILY' if deadline else 'MANUAL',
                **activity_values(dict(workflow='assistant', sources=[source] if source else [],
                    presentation='table_import', implementation_status='mock',
                    repeatable=activity_id == 'NTNF_DI_QUOTES')))
            fields = ','.join(values)
            conn.execute(f"INSERT OR IGNORE INTO UGM_ROUTINE_ACTIVITIES({fields}) VALUES({','.join('?' for _ in values)})", tuple(values.values()))
