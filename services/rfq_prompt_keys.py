"""RFQ prompt names and the migration from activity-first keys."""

from contextlib import closing
import sqlite3

PROMPT_KEY = "derivatives_parse_strategy"
CLASSIFICATION_PROMPT_KEY = "derivatives_classify_strategy"
RFQ_TEXT_PROMPT_KEY = "derivatives_rfq_text"


def rfq_fill_prompt_key(asset_class):
    return f"{asset_class}_fill"


def migrate_rfq_prompt_keys(database_path):
    renames = {
        **{f"fill_{asset}": rfq_fill_prompt_key(asset) for asset in ("sovereign", "corporate", "derivatives")},
        "parse_derivative_strategy": PROMPT_KEY,
        "classify_derivative_strategy": CLASSIFICATION_PROMPT_KEY,
        "draft_derivative_rfq_text": RFQ_TEXT_PROMPT_KEY,
        "derivatives_draft_rfq_text": RFQ_TEXT_PROMPT_KEY,
    }
    with closing(sqlite3.connect(database_path, timeout=30)) as conn, conn:
        conn.executemany(
            "UPDATE AI_PROMPTS SET PROMPT_KEY=? WHERE FEATURE='rfq' AND PROMPT_KEY=?",
            [(new, old) for old, new in renames.items()],
        )
