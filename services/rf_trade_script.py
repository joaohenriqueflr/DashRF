"""Integration points for the UBS CSV reader. No AI is involved.

Dates are datetime.date objects supplied by the dedicated routine controls.
Keep the reader free of SQLite writes. Use the supplied connection in the writer
so the operational changes and the execution log commit or roll back together.
"""

from datetime import date


SCRIPT_CONFIGURED = False
SQLITE_WRITER_CONFIGURED = False


def read_trades(data_inicio: date, data_fim: date):
    """Return a pandas.DataFrame containing every trade in the inclusive range."""
    # ===== INSIRA AQUI O SCRIPT DE LEITURA DOS CSVs NO AMBIENTE UBS =====
    # data_inicio e data_fim vêm dos componentes da rotina, não do chat.
    # Adapte seu script para usar essas datas e terminar com:
    # return df_negocios
    # Depois de configurar a leitura, altere SCRIPT_CONFIGURED para True.
    raise NotImplementedError("O script de leitura dos negócios RF ainda não foi configurado.")
    # ===== FIM DO BLOCO DE LEITURA =====


def write_trades(conn, dataframe, *, username, execution_id):
    """Write the DataFrame using conn; return a JSON-serializable count summary.

    Define the destination, columns and duplicate/reprocessing policy here after
    inspecting the UBS DataFrame. Do not commit, close conn or use to_sql with a
    raw sqlite3 connection (it may commit independently of the executor).
    """
    # ===== INSIRA AQUI O MAPEAMENTO DO DATAFRAME PARA O SQLITE =====
    # Use conn.execute / conn.executemany com parâmetros.
    # Exemplo de retorno: {"inserted": 100, "updated": 20, "unchanged": 5}
    # Depois de configurar a persistência, altere SQLITE_WRITER_CONFIGURED
    # para True. Nenhuma tabela ou chave de negócios é presumida pela aplicação.
    raise NotImplementedError("O destino dos negócios RF no SQLite ainda não foi configurado.")
    # ===== FIM DO BLOCO DE PERSISTÊNCIA =====


def is_configured():
    return SCRIPT_CONFIGURED and SQLITE_WRITER_CONFIGURED


def parse_dates(data_inicio, data_fim):
    try:
        start = date.fromisoformat(data_inicio)
        end = date.fromisoformat(data_fim)
    except (TypeError, ValueError):
        raise ValueError("Selecione a data inicial e a data final nos campos da rotina.") from None
    if start > end:
        raise ValueError("A data inicial deve ser anterior ou igual à data final.")
    return start, end


def extract_trades(start, end):
    """Validate the integration's output without serializing rows to the model."""
    import pandas as pd

    dataframe = read_trades(start, end)
    if not isinstance(dataframe, pd.DataFrame):
        raise ValueError("O script deve retornar um pandas.DataFrame com todos os negócios.")
    if not len(dataframe.columns) or not dataframe.columns.is_unique:
        raise ValueError("O DataFrame deve ter colunas definidas e sem nomes duplicados.")
    if any(not isinstance(name, str) or not name.strip() for name in dataframe.columns):
        raise ValueError("As colunas do DataFrame devem ter nomes textuais não vazios.")
    return dataframe
