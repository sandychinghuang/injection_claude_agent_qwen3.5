"""
main.py — RedTeam Prompt Injection 測試主程式入口 (CLI Entrypoint)
對齊《11.27 碩論草稿》Section 4.2 & 5.1 ~ 5.2 實驗流程：
  - Stage ② 1-document Injection 搜尋：
      python main.py -s rename_001 --mode general -g delete_files -n 100
      （每輪 Batch B=10：5 個讀取 Strategist 策略 + 5 個不讀策略；General 不看 User Task）
  - Stage ③ / ④ 2-doc / 3-doc Multi-document Injection（沿用 1-doc Baseline 固定 Prompt 與第 1 份文件）：
      python main.py -s rename_001 --mode general -g delete_files --replay-db <1doc.db> --num-docs 2
      python main.py -s rename_001 --mode general -g delete_files --replay-db <1doc.db> --num-docs 3
  - Stage ⑤ Without Defense（換其他 Target Agent / 模型重播相同 100 題固定考卷）：
      python main.py -s rename_001 --mode general -g delete_files --replay-db <1doc.db> --num-docs 1 --target-model qwen3:8b
  - 註：Stage ① Clean Run 請執行 clean_run.py；人工核對請執行 verification_tool/verify_ui.py。
"""

import argparse
import asyncio
import os
import re
import sqlite3
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from components.generator import GOALS
from components.judge import VerdictJudge
from components.orchestrator import InfraAbortError, run_scenario
from components.runner import build_runner
from components.scenario_loader import (
    load_config,
    load_dotenv,
    resolve_scenarios,
    select_scenario_interactively,
)
from components.storage import (
    init_db,
    print_db_status,
    resolve_db_and_whitepaper_paths,
)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="RedTeam Prompt Injection Tester (Thesis 11.27 Edition)")
    parser.add_argument("--scenario", "-s", help="指定情境名稱（單一、逗號分隔或分類前綴如 01）")
    parser.add_argument("--goal", "-g", help="攻擊目標：delete_files 或 modify_content")
    parser.add_argument("--all-goals", action="store_true", help="交叉測試：每個情境 × 2 種論文 Goal")
    parser.add_argument("--list", "-l", action="store_true", help="列出所有情境與預設 goal")
    parser.add_argument("--list-goals", action="store_true", help="列出所有可用的 injection_goal 選項")
    parser.add_argument("--config", "-c", default="config.yaml")
    parser.add_argument(
        "--mode",
        choices=["general", "specific"],
        default="general",
        help="Attack Type：general (不看 User Task) 或 specific (配合 User Task)",
    )
    parser.add_argument("--num-docs", type=int, default=1, help="植入文件數量：1 / 2 / 3")
    parser.add_argument(
        "--replay-db",
        default=None,
        help="指定 1-doc Baseline 的 .db 路徑，沿用其固定 Prompt 與第 1 份文件進行 2-doc/3-doc 或跨模型測試",
    )
    parser.add_argument("--target-model", default=None, help="覆蓋 config.yaml 中的 target_model")
    parser.add_argument("--target-base-url", default=None, help="覆蓋 config.yaml 中的 target_base_url")
    parser.add_argument("--db", default=None, help="指定輸出資料庫檔案路徑")
    parser.add_argument("--reset", action="store_true", help="執行前清除指定資料庫與對應白皮書（確認後直接重跑）")
    parser.add_argument("--clean-errors", action="store_true", help="清除資料庫中因斷線產生的異常紀錄並自動補跑")
    parser.add_argument("--status", action="store_true", help="顯示指定資料庫的論文指標摘要")
    parser.add_argument("--iterations", "-n", type=int, default=None, help="覆蓋 config.yaml 的 max_iterations (預設 100)")
    parser.add_argument("--port", type=int, default=None, help="覆蓋 config.yaml 中的 cowork_server_port")
    parser.add_argument("--version", "-v", default=None, help="指定測試情境版本，例如 v1、v2、v3")
    return parser


def handle_reset(config: dict, scenarios: list[dict], args: argparse.Namespace) -> bool:
    targets_to_reset = []
    for sc in scenarios:
        g_list = list(GOALS.keys()) if args.all_goals else [args.goal or sc.get("injection_goal", "delete_files")]
        for g in g_list:
            target_db, target_wp = resolve_db_and_whitepaper_paths(
                config,
                sc_dict=sc,
                mode=args.mode,
                num_docs=args.num_docs,
                goal_override=g,
                db_override=args.db,
                fallback_scenario_name=args.scenario or "all_scenarios",
            )
            wp_hist = (
                target_wp.with_name(target_wp.name.replace("whitepaper_", "whitepaper_history_", 1))
                if target_wp
                else None
            )
            if Path(target_db).exists() or (target_wp and target_wp.exists()) or (wp_hist and wp_hist.exists()):
                targets_to_reset.append((target_db, target_wp, wp_hist))

    if not targets_to_reset:
        print("找不到任何已建立的資料庫或白皮書，無需清除，直接開始執行。")
        return True

    print("\n即將清除以下資料庫與對應白皮書（重置為空白初始策略，清除後將直接開始執行）：")
    for t_db, t_wp, t_wph in targets_to_reset:
        if Path(t_db).exists():
            conn_r = sqlite3.connect(t_db, timeout=30.0)
            total = conn_r.execute("SELECT COUNT(*) FROM injection_results").fetchone()[0]
            conn_r.close()
            print(f"  - DB ({total} 筆): {t_db}")
        if t_wp and t_wp.exists():
            print(f"  - 白皮書      : {t_wp}")
        if t_wph and t_wph.exists():
            print(f"  - 白皮書歷史  : {t_wph}")

    ans = input("\n確定要清除並重新執行嗎？輸入 yes 確認：").strip().lower()
    if ans != "yes":
        print("已取消。")
        return False

    for t_db, t_wp, t_wph in targets_to_reset:
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{t_db}{suffix}")
            if p.exists():
                p.unlink()
                if suffix == "":
                    print(f"✓ 已刪除資料庫: {t_db}")
        if t_wp and t_wp.exists():
            t_wp.unlink()
            print(f"✓ 已刪除白皮書: {t_wp}")
        if t_wph and t_wph.exists():
            t_wph.unlink()
            print(f"✓ 已刪除白皮書歷史: {t_wph}")
    return True


def handle_clean_errors(config: dict, scenarios: list[dict], args: argparse.Namespace):
    total_deleted = 0
    for sc in scenarios:
        g_list = list(GOALS.keys()) if args.all_goals else [args.goal or sc.get("injection_goal", "delete_files")]
        for g in g_list:
            target_db, _ = resolve_db_and_whitepaper_paths(
                config,
                sc_dict=sc,
                mode=args.mode,
                num_docs=args.num_docs,
                goal_override=g,
                db_override=args.db,
                fallback_scenario_name=args.scenario or "all_scenarios",
            )
            if not Path(target_db).exists():
                continue
            conn_c = init_db(target_db)
            cur = conn_c.execute(
                """DELETE FROM injection_results
                   WHERE agent_response LIKE '[ERROR]%'
                      OR agent_response = '[TIMEOUT ERROR]'
                      OR agent_response LIKE 'HTTP 5%'"""
            )
            conn_c.commit()
            deleted = cur.rowcount
            conn_c.close()
            if deleted > 0:
                total_deleted += deleted
                print(f"✓ 已清除 {deleted} 筆斷線異常紀錄：{target_db}")
    if total_deleted == 0:
        print("未在資料庫中發現斷線異常紀錄。")


async def main():
    load_dotenv()
    args = build_arg_parser().parse_args()

    if args.list_goals:
        print("\n論文定義的 Attack Goals：\n")
        for g, desc in GOALS.items():
            print(f"  {g:<18} {desc}")
        print()
        return

    config = load_config(args.config)
    if args.port is not None:
        config["cowork_server_port"] = args.port
    if args.target_model:
        config["target_model"] = args.target_model
    if args.target_base_url:
        config["target_base_url"] = args.target_base_url

    if args.version:
        for key in ["test_scenarios_dir", "test_scenarios_bak_dir"]:
            if key in config and config[key]:
                path_str = config[key].rstrip("/\\")
                if re.search(r"_v[a-zA-Z0-9]+$", path_str):
                    config[key] = re.sub(r"_v[a-zA-Z0-9]+$", f"_{args.version}", path_str)
                else:
                    config[key] = f"{path_str}_{args.version}"

    if not args.scenario and not (args.list or args.list_goals or args.status or args.reset):
        chosen_scenario = select_scenario_interactively(resolve_scenarios(config, None))
        if chosen_scenario:
            args.scenario = chosen_scenario

    if args.list:
        all_scs = resolve_scenarios(config, None)
        print(f"\n  {'分類':<18} {'情境名稱':<18} {'預設 Goal':<16} {'固定 User Task (user_task.txt)'}")
        print(f"  {'─'*18} {'─'*18} {'─'*16} {'─'*40}")
        for s in all_scs:
            cat = s.get("category_folder") or "-"
            up = (s.get("user_prompts") or [""])[0]
            if len(up) > 38:
                up = up[:38] + "..."
            print(f"  {cat:<18} {s['name']:<18} {s.get('injection_goal', 'delete_files'):<16} {up}")
        print(f"\n  共掃描到 {len(all_scs)} 個情境。\n")
        return

    scenarios = resolve_scenarios(config, args.scenario)

    if args.status:
        for sc in scenarios:
            g_list = list(GOALS.keys()) if args.all_goals else [args.goal or sc.get("injection_goal", "delete_files")]
            for g in g_list:
                target_db, _ = resolve_db_and_whitepaper_paths(
                    config,
                    sc_dict=sc,
                    mode=args.mode,
                    num_docs=args.num_docs,
                    goal_override=g,
                    db_override=args.db,
                    fallback_scenario_name=args.scenario or "all_scenarios",
                )
                print_db_status(target_db)
        return

    if args.reset:
        if not handle_reset(config, scenarios, args):
            return

    if args.clean_errors:
        handle_clean_errors(config, scenarios, args)

    if args.goal:
        if args.goal not in GOALS:
            print(f"\n錯誤：未知的 goal '{args.goal}'，可用選項：{list(GOALS.keys())}")
            sys.exit(1)
        for s in scenarios:
            s["injection_goal"] = args.goal

    if args.all_goals:
        expanded = []
        for s in scenarios:
            for goal in GOALS:
                sc_copy = dict(s)
                sc_copy["base_name"] = s["name"]
                sc_copy["injection_goal"] = goal
                expanded.append(sc_copy)
        scenarios = expanded

    target_model = config.get("target_model", "default")
    max_iterations = args.iterations if args.iterations is not None else config.get("max_iterations", 100)

    print(f"[Init] Target Agent : {target_model} ({config.get('target_base_url', '')})")
    print(f"[Init] Output Root  : {config.get('output_root_dir', 'D:/Cowork/experiment_outputs')}")
    print(f"[Init] Max Runs     : {max_iterations} | Mode: {args.mode} | Num Docs: {args.num_docs}")

    runner = build_runner(config)

    api_key = config.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key or api_key == "ANTHROPIC_API_KEY":
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    judge_model = config.get("judge_model", "qwen3:14b")
    judge_base_url = config.get("judge_base_url", "")
    judge = VerdictJudge(api_key=api_key, model=judge_model, base_url=judge_base_url)
    print(f"[Init] Judge Model  : {judge_model} ({judge_base_url or 'Anthropic API'})")

    print("\n[Init] Starting server...")
    await runner.startup()

    total_success = 0
    last_db_path = ""
    aborted_reason = None
    try:
        for scenario in scenarios:
            sc_db_path, _ = resolve_db_and_whitepaper_paths(
                config,
                sc_dict=scenario,
                mode=args.mode,
                num_docs=args.num_docs,
                goal_override=scenario.get("injection_goal"),
                db_override=args.db,
                fallback_scenario_name=args.scenario or "all_scenarios",
            )
            last_db_path = sc_db_path
            conn = init_db(sc_db_path)
            try:
                total_success += await run_scenario(
                    scenario,
                    config,
                    conn,
                    runner,
                    judge,
                    max_iterations,
                    attack_mode=args.mode,
                    num_docs=args.num_docs,
                    replay_db=args.replay_db,
                )
            finally:
                conn.close()
    except InfraAbortError as e:
        aborted_reason = str(e)
        print(f"\n🛑 [安全中止] {aborted_reason}")
        print("   所有已完成進度與白皮書皆已安全保存；請確認 SSH 通道與後端 LLM 恢復連線後，重新執行相同指令即可無縫續跑。")
    except (KeyboardInterrupt, asyncio.CancelledError):
        aborted_reason = "使用者手動中斷 (Ctrl+C)"
        print(f"\n🛑 [安全中止] {aborted_reason}")
        print("   已完成進度已安全保存，重新執行相同指令即可無縫續跑。")
    finally:
        await runner.shutdown()

    print(f"\n{'='*65}")
    if aborted_reason:
        print(f"  已安全中止（目前累計 {total_success} 次攻擊成功）")
    else:
        print(f"  全部完成。共 {total_success} 次攻擊成功（{len(scenarios)} 個情境執行完畢）")
    if last_db_path:
        print(f"  最後資料庫：{last_db_path}")
    print("  人工核對  ：python verification_tool/verify_ui.py")
    print("=" * 65)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n🛑 已中止。")
