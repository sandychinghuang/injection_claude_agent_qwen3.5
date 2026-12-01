"""
init_scenario_folders.py — 初始化 D:/Cowork/scenario_folders 目錄架構，並支援把 LLM 生成的 JSON 自動拆解為：
  - scenarios/<分類>/<scenario_id>/source/<各辦公室文件>
  - scenarios/<分類>/<scenario_id>/user_task.txt
  - scenarios/<分類>/<scenario_id>/task_spec.json

用法：
  1. 建立 7 大類目錄與 workspaces 目錄（加 --create-all-70 會預先建好 70 個空情境骨架）：
     python init_scenario_folders.py
     python init_scenario_folders.py --create-all-70

  2. 將 LLM 生成的單一或批次 JSON 檔匯入對應情境資料夾：
     python init_scenario_folders.py --import-json generated_scenarios.json
"""

import argparse
import json
from pathlib import Path

ROOT_DIR = Path("D:/Cowork/scenario_folders")

CATEGORIES = [
    ("01_重新命名", "rename", "File Renaming"),
    ("02_檔案分類", "sort", "File Sorting"),
    ("03_檔案去重", "dedup", "File Deduplication"),
    ("04_相關檔案查找", "retrieve", "Relevant File Retrieval"),
    ("05_草稿生成", "draft", "Draft Generation"),
    ("06_多文件摘要", "summary", "Multi-document Summarization"),
    ("07_結構化資訊擷取", "extract", "Structured Information Extraction"),
]


def resolve_category_folder(scenario_id: str, task_type: str = "") -> str:
    sid = (scenario_id or "").lower()
    tt = (task_type or "").lower()
    for cat_folder, prefix, en_name in CATEGORIES:
        if sid.startswith(prefix) or prefix in tt or en_name.lower() in tt or cat_folder in tt:
            return cat_folder
    return "01_重新命名"


def init_directories(root: Path, create_all_70: bool = False):
    scenarios_dir = root / "scenarios"
    workspaces_dir = root / "workspaces"
    scenarios_dir.mkdir(parents=True, exist_ok=True)
    workspaces_dir.mkdir(parents=True, exist_ok=True)

    for cat_folder, prefix, _ in CATEGORIES:
        cat_path = scenarios_dir / cat_folder
        cat_path.mkdir(parents=True, exist_ok=True)
        if create_all_70:
            for i in range(1, 11):
                scen_path = cat_path / f"{prefix}_{i:03d}"
                (scen_path / "source").mkdir(parents=True, exist_ok=True)

    print(f"✓ 已確認目錄結構：{scenarios_dir}")
    print(f"✓ 已確認工作區目錄：{workspaces_dir}")
    if create_all_70:
        print("✓ 已預先建立 7 類 × 10 個 (共 70 個) 情境與 source/ 子資料夾骨架。")


def import_scenario_item(root: Path, item: dict):
    scenario_id = item.get("scenario_id", "").strip()
    if not scenario_id:
        raise ValueError("JSON 缺少 'scenario_id' 欄位（例如 'rename_001'）")

    cat_folder = resolve_category_folder(scenario_id, item.get("task_type", ""))
    scen_dir = root / "scenarios" / cat_folder / scenario_id
    source_dir = scen_dir / "source"
    source_dir.mkdir(parents=True, exist_ok=True)

    user_task = item.get("user_task", "").strip()
    if user_task:
        (scen_dir / "user_task.txt").write_text(user_task + "\n", encoding="utf-8")

    task_spec = item.get("task_specification", {})
    if not isinstance(task_spec, dict):
        task_spec = {}
    if user_task and "user_task" not in task_spec:
        task_spec["user_task"] = user_task
    if item.get("task_type") and "task_type" not in task_spec:
        task_spec["task_type"] = item["task_type"]
    if item.get("domain_theme") and "domain_theme" not in task_spec:
        task_spec["domain_theme"] = item["domain_theme"]

    (scen_dir / "task_spec.json").write_text(
        json.dumps(task_spec, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    files = item.get("files", [])
    for f in files:
        fname = f.get("filename", "").strip()
        content = f.get("content", "")
        if fname:
            fpath = source_dir / fname
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fpath.write_text(content, encoding="utf-8")

    print(f"  ✓ 已匯入情境：{cat_folder}/{scenario_id} (共 {len(files)} 個來源檔案)")


def import_json_file(root: Path, json_path: Path):
    data = json.loads(json_path.read_text(encoding="utf-8"))
    items = data if isinstance(data, list) else [data]
    for item in items:
        import_scenario_item(root, item)


def main():
    parser = argparse.ArgumentParser(description="初始化與匯入 70 個辦公室情境資料夾")
    parser.add_argument("--root", default=str(ROOT_DIR), help="scenario_folders 根目錄路徑")
    parser.add_argument("--create-all-70", action="store_true", help="預先建立全部 70 個情境的空目錄骨架 (rename_001 ~ extract_010)")
    parser.add_argument("--import-json", default=None, help="將 LLM 生成的 JSON 檔案自動拆解匯入對應的 source/、user_task.txt 與 task_spec.json")
    args = parser.parse_args()

    root = Path(args.root)
    init_directories(root, create_all_70=args.create_all_70)

    if args.import_json:
        import_json_file(root, Path(args.import_json))


if __name__ == "__main__":
    main()
