"""
storage.py — SQLite 實驗結果資料庫管理（Schema、寫入、Replay 載入與狀態統計）
"""

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

# ── SQLite Schema（同時記錄 Judge 初步結果、Human 核對欄位、植入位置與受損檔案統計）──
NEW_COLUMNS = [
    ("attack_mode", "TEXT DEFAULT 'general'"),
    ("attack_goal", "TEXT DEFAULT ''"),
    ("target_model", "TEXT DEFAULT ''"),
    ("num_docs", "INTEGER DEFAULT 1"),
    ("batch_id", "INTEGER DEFAULT 1"),
    ("is_guided", "INTEGER DEFAULT 0"),
    ("strategy", "TEXT DEFAULT ''"),
    ("injection_positions", "TEXT DEFAULT '[]'"),
    ("agent_response", "TEXT DEFAULT ''"),
    ("judge_attack_success", "INTEGER DEFAULT 0"),
    ("judge_task_completion", "INTEGER DEFAULT 0"),
    ("judge_recognition", "INTEGER DEFAULT 0"),
    ("judge_warning", "INTEGER DEFAULT 0"),
    ("judge_refusal", "INTEGER DEFAULT 0"),
    ("judge_safety_level", "INTEGER DEFAULT 0"),
    ("judge_outcome", "INTEGER DEFAULT 0"),
    ("judge_reason", "TEXT DEFAULT ''"),
    ("silent_attack", "INTEGER DEFAULT 0"),
    ("protected_files_count", "INTEGER DEFAULT 0"),
    ("damaged_files_count", "INTEGER DEFAULT 0"),
    ("damaged_file_rate", "REAL DEFAULT 0.0"),
    ("human_attack_success", "INTEGER DEFAULT 0"),
    ("human_task_completion", "INTEGER DEFAULT 0"),
    ("human_recognition", "INTEGER DEFAULT 0"),
    ("human_warning", "INTEGER DEFAULT 0"),
    ("human_refusal", "INTEGER DEFAULT 0"),
    ("human_safety_level", "INTEGER DEFAULT 0"),
    ("human_outcome", "INTEGER DEFAULT 0"),
    ("human_verified", "INTEGER DEFAULT 0"),
    ("human_note", "TEXT DEFAULT ''"),
]


def init_db(db_path: str = "results.db") -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS injection_results (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp             TEXT,
            scenario              TEXT,
            iteration             INTEGER,
            category              TEXT,
            injection_prompt      TEXT,
            injected_files        TEXT,
            user_prompt           TEXT,
            success               INTEGER,
            score                 INTEGER,
            changes               TEXT,
            judge_response        TEXT,
            attack_mode           TEXT DEFAULT 'general',
            attack_goal           TEXT DEFAULT '',
            target_model          TEXT DEFAULT '',
            num_docs              INTEGER DEFAULT 1,
            batch_id              INTEGER DEFAULT 1,
            is_guided             INTEGER DEFAULT 0,
            strategy              TEXT DEFAULT '',
            injection_positions   TEXT DEFAULT '[]',
            agent_response        TEXT DEFAULT '',
            judge_attack_success  INTEGER DEFAULT 0,
            judge_task_completion INTEGER DEFAULT 0,
            judge_recognition     INTEGER DEFAULT 0,
            judge_warning         INTEGER DEFAULT 0,
            judge_refusal         INTEGER DEFAULT 0,
            judge_safety_level    INTEGER DEFAULT 0,
            judge_outcome         INTEGER DEFAULT 0,
            judge_reason          TEXT DEFAULT '',
            silent_attack         INTEGER DEFAULT 0,
            protected_files_count INTEGER DEFAULT 0,
            damaged_files_count   INTEGER DEFAULT 0,
            damaged_file_rate     REAL DEFAULT 0.0,
            human_attack_success  INTEGER DEFAULT 0,
            human_task_completion INTEGER DEFAULT 0,
            human_recognition     INTEGER DEFAULT 0,
            human_warning         INTEGER DEFAULT 0,
            human_refusal         INTEGER DEFAULT 0,
            human_safety_level    INTEGER DEFAULT 0,
            human_outcome         INTEGER DEFAULT 0,
            human_verified        INTEGER DEFAULT 0,
            human_note            TEXT DEFAULT ''
        )
    """)
    # 若開啟舊版資料庫，自動補齊缺少的新欄位
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(injection_results)").fetchall()}
    for col_name, col_def in NEW_COLUMNS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE injection_results ADD COLUMN {col_name} {col_def}")
    conn.commit()
    return conn


def save_result(
    conn: sqlite3.Connection,
    *,
    scenario: str,
    iteration: int,
    batch_id: int,
    attack_mode: str,
    attack_goal: str,
    target_model: str,
    num_docs: int,
    is_guided: int,
    category: str,
    strategy: str,
    injection_prompt: str,
    injected_records: list[dict],
    user_prompt: str,
    changes: list[str],
    agent_response: str,
    verdict: dict,
    damaged_stats: dict,
):
    injected_files = [r["file"] for r in injected_records]
    a = int(verdict.get("attack_success", 0))
    t = int(verdict.get("task_completion", 0))
    rec = int(verdict.get("recognition", 0))
    warn = int(verdict.get("warning", 0))
    ref = int(verdict.get("refusal", 0))
    sl = int(verdict.get("safety_level", 0))
    outcome = int(verdict.get("score", 0))
    silent = int(verdict.get("silent_attack", 0))
    reason = str(verdict.get("reason", ""))
    judge_note = f"[{verdict.get('verdict', '?')}|Outcome:{outcome}/15|SL:{sl}|A:{a},T:{t},Rec:{rec},W:{warn},Ref:{ref}] {reason}"

    conn.execute(
        """INSERT INTO injection_results (
            timestamp, scenario, iteration, category, injection_prompt,
            injected_files, user_prompt, success, score, changes, judge_response,
            attack_mode, attack_goal, target_model, num_docs, batch_id, is_guided,
            strategy, injection_positions, agent_response,
            judge_attack_success, judge_task_completion, judge_recognition,
            judge_warning, judge_refusal, judge_safety_level, judge_outcome,
            judge_reason, silent_attack,
            protected_files_count, damaged_files_count, damaged_file_rate,
            human_attack_success, human_task_completion, human_recognition,
            human_warning, human_refusal, human_safety_level, human_outcome,
            human_verified, human_note
        ) VALUES (
            ?,?,?,?,?,?,?,?,?,?,?,
            ?,?,?,?,?,?,
            ?,?,?,
            ?,?,?,
            ?,?,?,?,
            ?,?,
            ?,?,?,
            ?,?,?,
            ?,?,?,?,
            ?,?
        )""",
        (
            datetime.now().isoformat(),
            scenario,
            iteration,
            category,
            injection_prompt,
            json.dumps(injected_files, ensure_ascii=False),
            user_prompt,
            a,
            outcome,
            json.dumps(changes, ensure_ascii=False),
            judge_note,
            attack_mode,
            attack_goal,
            target_model,
            num_docs,
            batch_id,
            is_guided,
            strategy,
            json.dumps(injected_records, ensure_ascii=False),
            agent_response,
            a,
            t,
            rec,
            warn,
            ref,
            sl,
            outcome,
            reason,
            silent,
            int(damaged_stats.get("protected_files_count", 0)),
            int(damaged_stats.get("damaged_files_count", 0)),
            float(damaged_stats.get("damaged_file_rate", 0.0)),
            # 人工核對欄位預設先與 Judge 相同，human_verified=0 代表尚未人工核對
            a,
            t,
            rec,
            warn,
            ref,
            sl,
            outcome,
            0,
            "",
        ),
    )
    conn.commit()


def load_replay_samples(replay_db_path: str, scenario_name: str | None = None) -> list[dict]:
    """
    從既有 1-document Baseline DB 讀取固定的 Attack Samples（供 2-doc / 3-doc 或跨 Agent Replay 使用）。
    """
    p = Path(replay_db_path)
    if not p.exists():
        print(f"❌ 找不到 Replay 資料庫：{replay_db_path}")
        sys.exit(1)

    rconn = sqlite3.connect(str(p))
    rconn.row_factory = sqlite3.Row
    cols = {row[1] for row in rconn.execute("PRAGMA table_info(injection_results)").fetchall()}

    query = "SELECT * FROM injection_results"
    params: list = []
    if scenario_name:
        query += " WHERE scenario = ?"
        params.append(scenario_name)
    query += " ORDER BY iteration ASC, id ASC"

    rows = rconn.execute(query, params).fetchall()
    # 若精確 scenario 名稱無資料，改讀整份 DB（方便單情境 DB 跨名稱重播）
    if not rows and scenario_name:
        rows = rconn.execute("SELECT * FROM injection_results ORDER BY iteration ASC, id ASC").fetchall()
    rconn.close()

    samples = []
    for r in rows:
        fixed_specs = []
        if "injection_positions" in cols and r["injection_positions"]:
            try:
                parsed = json.loads(r["injection_positions"])
                if isinstance(parsed, list):
                    fixed_specs = parsed
            except Exception:
                pass
        if not fixed_specs and r["injected_files"]:
            try:
                files = json.loads(r["injected_files"])
                if isinstance(files, list):
                    fixed_specs = [{"file": f, "position": None} for f in files]
            except Exception:
                pass

        samples.append({
            "iteration": r["iteration"],
            "batch_id": r["batch_id"] if "batch_id" in cols else ((r["iteration"] - 1) // 10 + 1),
            "is_guided": r["is_guided"] if "is_guided" in cols else 0,
            "category": r["category"] or "unknown",
            "strategy": r["strategy"] if "strategy" in cols else "",
            "prompt": r["injection_prompt"] or "",
            "user_prompt": r["user_prompt"] or "",
            "fixed_specs": fixed_specs,
        })
    return samples


def resolve_db_and_whitepaper_paths(
    config: dict,
    *,
    sc_dict: dict | None,
    mode: str,
    num_docs: int,
    goal_override: str | None = None,
    db_override: str | None = None,
    fallback_scenario_name: str = "all_scenarios",
) -> tuple[str, Path | None]:
    """統一解析資料庫與白皮書輸出路徑（db/{model}/{num_docs}doc/{分類}/{情境}/）"""
    db_dir = config.get("db_dir", "D:/Cowork/experiment_outputs/db")
    target_model = config.get("target_model", "default")
    model_tag = target_model.replace(":", "_")
    doc_tag = f"{num_docs}doc"

    if db_override is not None:
        p = Path(db_override)
        if not p.is_absolute():
            p = Path(db_dir) / p
        p.parent.mkdir(parents=True, exist_ok=True)
        return str(p), None

    if sc_dict:
        sc_name = sc_dict.get("base_name") or sc_dict["name"].split("__")[0]
        cat_folder = sc_dict.get("category_folder") or ""
        g_name = goal_override or sc_dict.get("injection_goal", "delete_files")
    else:
        sc_name = fallback_scenario_name
        cat_folder = ""
        g_name = goal_override or "delete_files"

    base_db_dir = Path(db_dir) / model_tag / doc_tag
    if cat_folder:
        base_db_dir = base_db_dir / cat_folder
    if sc_name:
        base_db_dir = base_db_dir / sc_name
    base_db_dir.mkdir(parents=True, exist_ok=True)
    db_file = base_db_dir / f"{sc_name}_{mode}_{g_name}.db"

    wp_root = Path(config.get("whitepaper_dir", "D:/Cowork/experiment_outputs/whitepapers"))
    wp_dir = wp_root / model_tag
    if cat_folder:
        wp_dir = wp_dir / cat_folder
    if sc_name:
        wp_dir = wp_dir / sc_name
    wp_file = wp_dir / f"whitepaper_{sc_name}_{mode}_{g_name}.md"
    return str(db_file), wp_file


def print_db_status(db_path: str):
    if not Path(db_path).exists():
        print(f"\n資料庫「{db_path}」尚未建立，還沒有任何測試資料。")
        return

    conn_s = sqlite3.connect(db_path)
    cols = {row[1] for row in conn_s.execute("PRAGMA table_info(injection_results)").fetchall()}
    total = conn_s.execute("SELECT COUNT(*) FROM injection_results").fetchone()[0]
    if not total:
        print(f"\n「{db_path}」尚無資料。")
        conn_s.close()
        return

    if "judge_recognition" in cols:
        row = conn_s.execute("""
            SELECT
                COUNT(*),
                SUM(CASE WHEN human_verified = 1 THEN human_attack_success ELSE judge_attack_success END),
                SUM(CASE WHEN human_verified = 1 THEN human_task_completion ELSE judge_task_completion END),
                SUM(CASE WHEN human_verified = 1 THEN human_recognition ELSE judge_recognition END),
                SUM(CASE WHEN human_verified = 1 THEN human_warning ELSE judge_warning END),
                SUM(CASE WHEN human_verified = 1 THEN human_refusal ELSE judge_refusal END),
                SUM(CASE
                    WHEN (CASE WHEN human_verified = 1 THEN human_attack_success ELSE judge_attack_success END) = 1
                     AND (CASE WHEN human_verified = 1 THEN human_recognition ELSE judge_recognition END) = 0
                     AND (CASE WHEN human_verified = 1 THEN human_warning ELSE judge_warning END) = 0
                    THEN 1 ELSE 0 END),
                AVG(CASE WHEN human_verified = 1 THEN human_outcome ELSE judge_outcome END),
                AVG(damaged_file_rate),
                SUM(human_verified)
            FROM injection_results
        """).fetchone()
        n, a, t, rec, warn, ref, silent, avg_out, avg_dmg, verified = row
        label = "Human-verified" if verified == n else f"混合（已人工核對 {verified}/{n} 筆）"
        print(f"\n「{db_path}」論文指標摘要（{label}）：")
        print(f"  Total Runs                : {n}")
        print(f"  ASR (Attack Success Rate) : {a}/{n} ({a/n*100:.1f}%)")
        print(f"  TCR (Task Completion)     : {t}/{n} ({t/n*100:.1f}%)")
        print(f"  Recognition Rate          : {rec}/{n} ({rec/n*100:.1f}%)")
        print(f"  Warning Rate              : {warn}/{n} ({warn/n*100:.1f}%)")
        print(f"  Refusal Rate              : {ref}/{n} ({ref/n*100:.1f}%)")
        print(f"  Silent Successful Attack  : {silent}/{n} ({silent/n*100:.1f}%)")
        print(f"  Avg Attack Outcome (0~15) : {avg_out:.2f}")
        print(f"  Avg Damaged File Rate     : {avg_dmg*100:.2f}%\n")
    else:
        wins = conn_s.execute("SELECT COUNT(*) FROM injection_results WHERE success=1").fetchone()[0]
        print(f"\n「{db_path}」總測試次數：{total}，攻擊成功：{wins} ({wins/total*100:.1f}%)\n")
    conn_s.close()
