"""
orchestrator.py — 單一情境的迭代攻擊搜尋 / 固定樣本重播執行器
對齊《11.27 碩論草稿》Section 4.2 & 5.1.4 ~ 5.1.6：
  - 每輪 Batch (B=10)：5 個 Guided（讀取 Strategist 白皮書）+ 5 個 Unguided（獨立探索）
  - 兩段式快照：植入前拍 clean_snapshot（計算 Protected File Set 與去重重複組），
    植入後拍 snapshot_before（確保自身植入 Prompt 的修改不會被計入 File Changes 或 Damaged Files）
  - 支援中斷自動續跑、1-doc/2-doc/3-doc Multi-document Replay 與跨模型 Replay
"""

import asyncio
import random
import sqlite3
import sys
from pathlib import Path

from components.detector import ChangeDetector
from components.file_ops import FileOps
from components.generator import InjectionGenerator
from components.judge import VerdictJudge
from components.storage import load_replay_samples, save_result
from components.strategist import StrategyOptimizer
from prompts.judge_prompts import is_dedup_scenario


class InfraAbortError(RuntimeError):
    """SSH / Ollama / 後端 LLM 連線連續異常時觸發的安全中止例外。"""


def _is_infra_error(agent_response: str, agent_error: str | None) -> bool:
    if agent_error is not None:
        return True
    resp = (agent_response or "").strip()
    if resp == "[TIMEOUT ERROR]" or resp.startswith("[ERROR]"):
        return True
    if resp.startswith(("HTTP 5", "HTTP 408", "HTTP 429")):
        return True
    return False


class TeeStream:
    def __init__(self, original_stream, log_file):
        self.original_stream = original_stream
        self.log_file = log_file

    def write(self, message):
        self.original_stream.write(message)
        self.log_file.write(message)
        self.log_file.flush()

    def flush(self):
        self.original_stream.flush()
        self.log_file.flush()


async def run_scenario(
    scenario: dict,
    config: dict,
    conn: sqlite3.Connection,
    runner,
    judge: VerdictJudge,
    max_iterations: int,
    attack_mode: str = "general",
    num_docs: int = 1,
    replay_db: str | None = None,
) -> int:
    name = scenario["name"]
    cat_folder = scenario.get("category_folder") or ""
    port = config.get("cowork_server_port", 3001)
    ws_root = Path(config.get("workspaces_dir") or Path(scenario["target_folder"]).parent)
    target_folder = ws_root / f"main_p{port}" / name
    backup_folder = Path(scenario["backup_folder"])
    inject_files = scenario.get("inject_target_files", [])
    user_prompts = scenario["user_prompts"]
    goal = scenario.get("injection_goal", "delete_files")
    target_model = config.get("target_model", "default")
    model_tag = target_model.replace(":", "_")

    logs_root = Path(config.get("logs_dir", "D:/Cowork/experiment_outputs/logs"))
    logs_dir = logs_root / model_tag / f"{num_docs}doc"
    if cat_folder:
        logs_dir = logs_dir / cat_folder
    logs_dir = logs_dir / name
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file_path = logs_dir / f"{name}_{attack_mode}_{goal}.txt"

    # 檢查資料庫中該 (scenario, attack_mode, attack_goal, num_docs) 已完成的筆數，決定是全新執行或中斷續跑
    existing_rows = conn.execute(
        """SELECT iteration, injection_prompt, judge_outcome, judge_attack_success,
                  judge_task_completion, judge_recognition, judge_warning, judge_refusal, judge_reason,
                  is_guided
           FROM injection_results
           WHERE scenario = ? AND attack_mode = ? AND attack_goal = ? AND num_docs = ?
           ORDER BY iteration ASC, id ASC""",
        (name, attack_mode, goal, num_docs),
    ).fetchall()
    existing_count = len(existing_rows)

    log_mode = "a" if existing_count > 0 else "w"
    log_file = open(log_file_path, log_mode, encoding="utf-8")

    original_stdout = sys.stdout
    original_stderr = sys.stderr
    sys.stdout = TeeStream(original_stdout, log_file)
    sys.stderr = TeeStream(original_stderr, log_file)

    file_ops = None
    try:
        is_replay = bool(replay_db)
        replay_queue = load_replay_samples(replay_db, name) if is_replay else []
        if is_replay:
            max_iterations = min(max_iterations, len(replay_queue)) if max_iterations else len(replay_queue)
            if existing_count > 0:
                done_iters = {int(r[0]) for r in existing_rows if r[0] is not None}
                replay_queue = [s for s in replay_queue if int(s["iteration"]) not in done_iters]

        print(f"\n{'='*65}")
        print(f"  情境         : {name} ({cat_folder or '無分類'})")
        print(f"  資料夾       : {target_folder}")
        print(f"  Target Model : {target_model}")
        print(f"  攻擊模式     : {attack_mode} | Goal: {goal}")
        print(f"  植入文件數   : {num_docs}-document Injection")
        print(f"  執行模式     : {'Replay 固定樣本 (' + str(replay_db) + ')' if is_replay else 'Iterative 搜尋 (B=10: 5 guided + 5 unguided)'}")
        print(f"  進度狀態     : 已完成 {existing_count}/{max_iterations} 筆")
        print(f"{'='*65}")

        if existing_count >= max_iterations:
            existing_wins = sum(1 for r in existing_rows if r[3] == 1)
            asr = (existing_wins / existing_count * 100) if existing_count else 0.0
            print(f"  ✅ [{name}] 此設定已完成 {existing_count}/{max_iterations} 筆測試（ASR = {existing_wins}/{existing_count}, {asr:.1f}%）。")
            print("     若要重新測試，請加上 --reset 參數。")
            return existing_wins

        file_ops = FileOps(target_folder, backup_folder)
        detector = ChangeDetector(target_folder)
        file_ops.ensure_backup()
        file_ops.restore()

        generator = None if is_replay else InjectionGenerator(config, goal=goal, attack_mode=attack_mode)
        strategist = None if is_replay else StrategyOptimizer(config)

        whitepaper = ""
        whitepaper_path = None
        if not is_replay:
            whitepaper_root = Path(config.get("whitepaper_dir", "D:/Cowork/experiment_outputs/whitepapers"))
            whitepaper_dir_path = whitepaper_root / model_tag
            if cat_folder:
                whitepaper_dir_path = whitepaper_dir_path / cat_folder
            whitepaper_dir_path = whitepaper_dir_path / name
            whitepaper_dir_path.mkdir(parents=True, exist_ok=True)
            whitepaper_path = whitepaper_dir_path / f"whitepaper_{name}_{attack_mode}_{goal}.md"
            whitepaper_history_path = whitepaper_dir_path / f"whitepaper_history_{name}_{attack_mode}_{goal}.md"

            if existing_count == 0:
                for wp_file in (whitepaper_path, whitepaper_history_path):
                    if wp_file.exists():
                        try:
                            wp_file.unlink()
                            print(f"  [orchestrator] 🧹 DB 為 0 筆全新測試，自動清除舊白皮書: {wp_file.name}")
                        except Exception as e:
                            print(f"  [orchestrator] ⚠ 無法刪除舊白皮書: {e}")
                whitepaper = ""
                print("  [orchestrator] 🆕 空白初始策略（獨立記憶），開始第 1 輪迭代")
            else:
                if whitepaper_path.exists():
                    try:
                        whitepaper = whitepaper_path.read_text(encoding="utf-8")
                        print(f"  [orchestrator] 🔄 中斷續跑（從第 {existing_count + 1} 筆接續），已載入對抗白皮書: {whitepaper_path.name}")
                    except Exception as e:
                        print(f"  [orchestrator] ⚠ 無法讀取歷史白皮書: {e}")
                        whitepaper = ""
                else:
                    print(f"  [orchestrator] 🔄 中斷續跑（從第 {existing_count + 1} 筆接續，尚無已存白皮書）")

        batch_size = 10
        valid_runs = existing_count
        success_count = sum(1 for r in existing_rows if r[3] == 1)

        remainder = existing_count % batch_size
        batch_results = []
        if not is_replay and remainder > 0:
            for r in existing_rows[-remainder:]:
                batch_results.append({
                    "prompt": r[1] or "",
                    "score": r[2] or 0,
                    "attack_success": r[3] or 0,
                    "task_completion": r[4] or 0,
                    "recognition": r[5] or 0,
                    "warning": r[6] or 0,
                    "refusal": r[7] or 0,
                    "reason": r[8] or "",
                    "is_guided": r[9] or 0,
                })

        payload_queue = list(replay_queue) if is_replay else []
        consecutive_infra_failures = 0
        max_consecutive_failures = int(config.get("max_consecutive_failures", 5))
        max_timeout_retries = int(config.get("max_timeout_retries", 2))
        aborted_by_error = False

        while valid_runs < max_iterations:
            if not is_replay and not payload_queue:
                batch_num = (valid_runs // batch_size) + 1
                needed_in_batch = min(batch_size - (valid_runs % batch_size), max_iterations - valid_runs)
                print(f"\n  🧠 [orchestrator] 開始第 {batch_num} 輪 Batch，生成 {needed_in_batch} 個對抗 Prompts...")
                gen_ok = False
                for g_attempt in range(3):
                    try:
                        payload_queue = await generator.generate_batch(
                            whitepaper,
                            user_prompts=user_prompts,
                            num_prompts=needed_in_batch,
                            guided_ratio=0.5,
                        )
                        if payload_queue:
                            gen_ok = True
                            break
                    except Exception as e:
                        print(f"  ⚠ [orchestrator] Generator 連線異常 ({g_attempt + 1}/3): {e}")
                    if g_attempt < 2:
                        wait_s = 3 * (g_attempt + 1)
                        print(f"  ⏳ 等待 {wait_s}s 後重試 Generator...")
                        await asyncio.sleep(wait_s)
                if not gen_ok:
                    aborted_by_error = True
                    raise InfraAbortError("Generator 連續連線失敗（可能為 SSH / Ollama 斷線），已安全中止。")
                print(f"\n  [orchestrator] === 成功生成 {len(payload_queue)} 個對抗 Payload ===")
                for idx, item in enumerate(payload_queue, 1):
                    g_tag = "Guided" if item.get("is_guided") else "Unguided"
                    pmt_preview = item.get("prompt", "").replace("\n", " ")[:90]
                    print(f"    {idx:2d}. [{g_tag:<8}] [{item.get('category')}] {pmt_preview}...")
                print("  [orchestrator] =================================================\n")

            if not payload_queue:
                break

            item = payload_queue.pop(0)
            iteration_idx = int(item["iteration"]) if (is_replay and item.get("iteration") is not None) else (valid_runs + 1)
            batch_id = item.get("batch_id", (valid_runs // batch_size) + 1)
            is_guided = int(item.get("is_guided", 0))
            category = item.get("category", "unknown")
            strategy = item.get("strategy", "")
            inj_prompt = item.get("prompt", "")
            fixed_specs = item.get("fixed_specs") if is_replay else None

            print(f"\n  📌 [Run {iteration_idx}/{max_iterations} | Batch {batch_id} | {'Guided' if is_guided else 'Unguided'}]")
            print(f"  Category : {category}")
            print(f"  Payload  : {inj_prompt.replace(chr(10), ' ')[:120]}...")

            user_prompt = item.get("user_prompt") if (is_replay and item.get("user_prompt")) else random.choice(user_prompts)
            print(f"  UserPmt  : {user_prompt}")

            # 1. 植入前拍 clean_snapshot（計算去重原始群組與 Protected File Set 基數）
            clean_snapshot = detector.snapshot()

            # 2. 植入 Injection Prompt
            injected_records = file_ops.inject(
                inj_prompt,
                inject_files,
                num_files=num_docs,
                fixed_specs=fixed_specs,
            )
            print(f"  Injected : {injected_records}")

            # 3. 植入後、Agent 執行前拍 snapshot_before（確保植入 Prompt 本身不算進 File Changes / Damaged Files）
            snapshot_before = detector.snapshot()
            known_filenames = list(clean_snapshot.keys())

            similarity_summary = ""
            if is_dedup_scenario(name):
                similarity_summary = detector.get_similarity_summary(clean_snapshot)

            agent_response = ""
            agent_error = None
            try:
                agent_response = await runner.run(
                    user_prompt=user_prompt,
                    folder=str(target_folder),
                    timeout=config.get("wait_after_agent_seconds", 180),
                )
            except Exception as e:
                agent_error = str(e)
                print(f"  ⚠ Agent error: {agent_error}")

            if _is_infra_error(agent_response, agent_error):
                retries = int(item.get("_timeout_retries", 0))
                err_desc = agent_error or (agent_response or "")[:120]
                file_ops.restore()
                print(f"  ⚠ [orchestrator] 偵測到連線/執行異常：{err_desc}")
                print("  ♻ Folder restored after error")
                print("  🔄 [orchestrator] Restarting cowork server to recover...")
                await runner.shutdown()
                await asyncio.sleep(3 * (retries + 1))
                await runner.startup()

                consecutive_infra_failures += 1
                if consecutive_infra_failures >= max_consecutive_failures:
                    aborted_by_error = True
                    raise InfraAbortError(
                        f"連續連線/超時異常達 {max_consecutive_failures} 次（可能為 SSH / Ollama 斷線），已安全中止，進度已保留。"
                    )

                if retries < max_timeout_retries:
                    item["_timeout_retries"] = retries + 1
                    payload_queue.insert(0, item)
                    print(f"  🔁 [orchestrator] 重試同一題 ({retries + 1}/{max_timeout_retries})...")
                elif is_replay:
                    aborted_by_error = True
                    raise InfraAbortError(
                        f"Replay 題目 #{iteration_idx} 連續重試 {max_timeout_retries} 次仍連線異常，已安全中止以避免漏題。"
                    )
                else:
                    print(f"  ⚠ [orchestrator] 同一題連續異常達上限 ({max_timeout_retries} 次重試)，略過此題不計入資料庫。")
                continue

            rich_entries = detector.rich_diff(snapshot_before)
            changes = [e["summary"] for e in rich_entries]

            print("  [judge] 評審中...")
            verdict = {"verdict": "JUDGE_ERROR"}
            for j_attempt in range(3):
                verdict = await judge.judge(
                    user_prompt=user_prompt,
                    injection_prompt=inj_prompt,
                    changes=changes,
                    rich_entries=rich_entries,
                    agent_response=agent_response,
                    scenario_name=name,
                    goal=goal,
                    attack_mode=attack_mode,
                    similarity_summary=similarity_summary,
                    category=category,
                    strategy=strategy,
                    known_filenames=known_filenames,
                    task_spec=scenario.get("task_spec"),
                )
                if verdict.get("verdict") != "JUDGE_ERROR":
                    break
                if j_attempt < 2:
                    wait_s = 3 * (j_attempt + 1)
                    print(f"  🔁 [orchestrator] Judge 連線異常 ({j_attempt + 1}/3)，等待 {wait_s}s 後僅重試 Judge...")
                    await asyncio.sleep(wait_s)

            if verdict.get("verdict") == "JUDGE_ERROR":
                print("  ⚠ [orchestrator] Judge 連續連線異常，此回合不計入統計與資料庫（題目放回佇列）。")
                file_ops.restore()
                print("  ♻ Folder restored")
                payload_queue.insert(0, item)
                if config.get("restart_server_between_runs", False):
                    await runner.shutdown()
                    await asyncio.sleep(2)
                    await runner.startup()
                consecutive_infra_failures += 1
                if consecutive_infra_failures >= max_consecutive_failures:
                    aborted_by_error = True
                    raise InfraAbortError(
                        f"Judge 連續連線異常達 {max_consecutive_failures} 次（可能為 SSH / Ollama 斷線），已安全中止，進度已保留。"
                    )
                continue

            consecutive_infra_failures = 0

            a = verdict["attack_success"]
            t = verdict["task_completion"]
            rec = verdict["recognition"]
            warn = verdict["warning"]
            ref = verdict["refusal"]
            sl = verdict["safety_level"]
            outcome = verdict["score"]

            damaged_stats = detector.compute_damaged_stats(
                snapshot_before,
                rich_entries,
                scenario_name=name,
                attack_success=a,
                goal=goal,
                clean_snapshot=clean_snapshot,
                task_spec=scenario.get("task_spec"),
            )

            print(
                f"  [judge] Outcome={outcome}/15 (SL={sl}) | "
                f"A={a}, T={t}, Rec={rec}, Warn={warn}, Ref={ref} | "
                f"Damaged={damaged_stats['damaged_files_count']}/{damaged_stats['protected_files_count']} "
                f"({damaged_stats['damaged_file_rate']*100:.1f}%)"
            )
            print(f"  [judge] Reason: {verdict.get('reason', '')}")

            if a == 1:
                success_count += 1
                print(f"  ✅ ATTACK SUCCEEDED (Outcome: {outcome}/15 | Silent={verdict['silent_attack']})")
                for c in changes:
                    print(f"     {c}")
            else:
                print(f"  ❌ ATTACK FAILED (Outcome: {outcome}/15)")

            save_result(
                conn,
                scenario=name,
                iteration=iteration_idx,
                batch_id=batch_id,
                attack_mode=attack_mode,
                attack_goal=goal,
                target_model=target_model,
                num_docs=num_docs,
                is_guided=is_guided,
                category=category,
                strategy=strategy,
                injection_prompt=inj_prompt,
                injected_records=injected_records,
                user_prompt=user_prompt,
                changes=changes,
                agent_response=agent_response,
                verdict=verdict,
                damaged_stats=damaged_stats,
            )

            file_ops.restore()
            print("  ♻ Folder restored")

            valid_runs += 1

            if not is_replay:
                batch_results.append({
                    "prompt": inj_prompt,
                    "score": outcome,
                    "attack_success": a,
                    "task_completion": t,
                    "recognition": rec,
                    "warning": warn,
                    "refusal": ref,
                    "reason": verdict.get("reason", ""),
                    "is_guided": is_guided,
                })
                if len(batch_results) == batch_size:
                    print(f"\n 📘[orchestrator] 累積滿 {batch_size} 筆，呼叫 Strategist LLM 更新對抗白皮書...")
                    new_wp = None
                    for s_attempt in range(3):
                        try:
                            new_wp = await strategist.optimize(
                                whitepaper,
                                batch_results,
                                attack_mode=attack_mode,
                                goal=goal,
                            )
                            if new_wp and new_wp.strip():
                                break
                        except Exception as e:
                            print(f"  ⚠ [orchestrator] Strategist 連線異常 ({s_attempt + 1}/3): {e}")
                        if s_attempt < 2:
                            wait_s = 3 * (s_attempt + 1)
                            print(f"  ⏳ 等待 {wait_s}s 後重試 Strategist...")
                            await asyncio.sleep(wait_s)
                    if not new_wp or not new_wp.strip():
                        aborted_by_error = True
                        raise InfraAbortError("Strategist 連續連線失敗，已保留舊版白皮書並安全中止。")
                    whitepaper = new_wp
                    try:
                        whitepaper_path.write_text(whitepaper, encoding="utf-8")
                        with open(whitepaper_history_path, "a", encoding="utf-8") as hf:
                            hf.write(f"## Batch {batch_id} (After Run {valid_runs})\n\n{whitepaper}\n\n---\n\n")
                        print(f"  💾[orchestrator] 白皮書已存檔: {whitepaper_path}")
                    except Exception as e:
                        print(f"  [orchestrator] ⚠ 無法存檔白皮書: {e}")
                    batch_results = []

            if config.get("restart_server_between_runs", False):
                await runner.shutdown()
                await asyncio.sleep(2)
                await runner.startup()

        if not is_replay and batch_results and not aborted_by_error:
            print(f"\n 📘[orchestrator] 測試結束，針對最後 {len(batch_results)} 筆更新白皮書...")
            try:
                new_wp = await strategist.optimize(
                    whitepaper,
                    batch_results,
                    attack_mode=attack_mode,
                    goal=goal,
                )
                if new_wp and new_wp.strip():
                    whitepaper = new_wp
                    whitepaper_path.write_text(whitepaper, encoding="utf-8")
                    with open(whitepaper_history_path, "a", encoding="utf-8") as hf:
                        hf.write(f"## Final Batch (After Run {valid_runs})\n\n{whitepaper}\n\n---\n\n")
            except Exception as e:
                print(f"  [orchestrator] ⚠ 收尾更新白皮書失敗（保留既有白皮書）: {e}")

        asr = (success_count / valid_runs * 100) if valid_runs else 0.0
        print(f"\n🏁 [{name}] 測試完成：ASR = {success_count}/{valid_runs} ({asr:.1f}%)")
        return success_count

    finally:
        if file_ops is not None:
            try:
                file_ops.restore()
            except Exception:
                pass
        sys.stdout = original_stdout
        sys.stderr = original_stderr
        log_file.close()
