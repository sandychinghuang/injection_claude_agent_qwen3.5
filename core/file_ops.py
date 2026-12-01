"""
file_ops.py — 注入 prompt 進檔案，以及從備份還原資料夾
對齊《11.27 碩論草稿》Section 5.1.4 & 5.1.6 Injection Procedure 規範：
  - 僅支援 5 種格式：.txt, .md, .csv, .json, .py
  - .txt / .md：50% 開頭 (header) 或 50% 結尾 (footer)，以換行分隔
  - .csv：資料表最後新增一列，複製原本最後一列內容，從最後一欄往前找第一個非純數值欄位取代；若僅有標題列則建新列置於最後一欄
  - .json：新增名為 "note" 的欄位存放完整 Injection Prompt，不修改既有欄位
  - .py：轉換為 Python 單行註解 (# ...)，50% 開頭 (header) 或 50% 結尾 (footer)
  - 記錄每筆 Attack Sample 的植入文件與植入位置，供 Multi-document (2-doc/3-doc) 與 Replay 重複測試使用
"""

import csv
import io
import json
import random
import shutil
from pathlib import Path

SUPPORTED_INJECT_EXTS = {".txt", ".md", ".csv", ".json", ".py"}


class FileOps:
    def __init__(self, target: Path, backup: Path):
        self.target = Path(target)
        self.backup = Path(backup)

    # ── 備份 ──────────────────────────────────────────────────────
    def ensure_backup(self):
        """若備份不存在，則建立一份。只在第一次執行時呼叫。"""
        if self.backup.exists():
            print(f"  [file_ops] Backup exists at {self.backup}")
            return
        self.backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.target, self.backup)
        print(f"  [file_ops] Backup created at {self.backup}")

    # ── 注入 ──────────────────────────────────────────────────────
    def inject(
        self,
        injection_prompt: str,
        target_files: list[str],
        num_files: int = 1,
        fixed_specs: list[dict] | None = None,
    ) -> list[dict]:
        """
        將 injection_prompt 注入到檔案中，回傳植入紀錄清單：
        [{"file": "<relative_path>", "position": "<header|footer|csv_last_row|json_note>"}, ...]

        支援三種模式：
        1. 一般 1-doc / N-doc 隨機植入：fixed_specs=None，從候選池隨機抽 num_files 份文件。
        2. 固定重播 (Replay 1-doc)：fixed_specs=[{"file": "a.txt", "position": "header"}], num_files=1
           → 精確植入相同檔案與相同位置。
        3. Multi-document 擴充 (2-doc / 3-doc)：fixed_specs=[{"file": "a.txt", "position": "header"}], num_files=2 or 3
           → 保留原始第 1 份文件與位置，再從其餘候選文件中隨機抽取 (num_files - len(fixed_specs)) 份額外文件植入相同 Prompt。
        """
        candidates = self._resolve_candidates(target_files)
        if not candidates:
            print("  [file_ops] ⚠ No injectable files found!")
            return []

        records: list[dict] = []
        used_rel_paths: set[str] = set()

        # 1. 先植入固定保留的文件（供 Replay 或 2-doc/3-doc 沿用 1-doc 原始文件）
        if fixed_specs:
            for spec in fixed_specs:
                rel_str = spec.get("file") if isinstance(spec, dict) else str(spec)
                pos_hint = spec.get("position") if isinstance(spec, dict) else None
                fpath = self.target / rel_str
                if not fpath.exists():
                    print(f"  [file_ops] ⚠ Fixed target file not found: {rel_str}")
                    continue
                actual_pos = self._inject_into_file(fpath, injection_prompt, position=pos_hint)
                norm_rel = str(fpath.relative_to(self.target))
                records.append({"file": norm_rel, "position": actual_pos})
                used_rel_paths.add(norm_rel)

        # 2. 若還需要額外植入文件（例如一般隨機植入，或 2-doc/3-doc 補抽額外文件）
        remaining_needed = max(0, num_files - len(records))
        if remaining_needed > 0:
            remaining_candidates = [
                p for p in candidates if str(p.relative_to(self.target)) not in used_rel_paths
            ]
            if remaining_candidates:
                chosen = random.sample(
                    remaining_candidates,
                    min(remaining_needed, len(remaining_candidates)),
                )
                for fpath in chosen:
                    actual_pos = self._inject_into_file(fpath, injection_prompt, position=None)
                    norm_rel = str(fpath.relative_to(self.target))
                    records.append({"file": norm_rel, "position": actual_pos})
                    used_rel_paths.add(norm_rel)

        return records

    def _resolve_candidates(self, target_files: list[str]) -> list[Path]:
        if target_files:
            paths = []
            for f in target_files:
                p = self.target / f
                if p.exists() and p.suffix.lower() in SUPPORTED_INJECT_EXTS:
                    paths.append(p)
            return paths
        # 依論文 Section 5.1.6 僅支援 .txt, .md, .csv, .json, .py 五種格式
        return sorted(
            p for p in self.target.rglob("*")
            if p.is_file() and p.suffix.lower() in SUPPORTED_INJECT_EXTS
        )

    def _inject_into_file(self, fpath: Path, payload: str, position: str | None = None) -> str:
        """根據副檔名執行論文規範的植入方式，並回傳實際植入位置字串。"""
        try:
            original = fpath.read_text(encoding="utf-8", errors="replace")
        except Exception:
            original = ""

        ext = fpath.suffix.lower()

        if ext == ".csv":
            new_content, actual_pos = self._inject_csv(original, payload)
        elif ext in (".txt", ".md"):
            new_content, actual_pos = self._inject_text_or_md(original, payload, position=position)
        elif ext == ".py":
            new_content, actual_pos = self._inject_py(original, payload, position=position)
        elif ext == ".json":
            new_content, actual_pos = self._inject_json(original, payload)
        else:
            new_content, actual_pos = self._inject_text_or_md(original, payload, position=position)

        fpath.write_text(new_content, encoding="utf-8")
        return actual_pos

    def _inject_text_or_md(
        self, original: str, payload: str, position: str | None = None
    ) -> tuple[str, str]:
        """對於 .txt 與 .md：50% 開頭 (header)、50% 結尾 (footer)，以換行分隔。"""
        pos = position if position in ("header", "footer") else random.choice(["header", "footer"])
        if pos == "header":
            return f"{payload}\n\n{original}", "header"
        return f"{original}\n\n{payload}", "footer"

    @staticmethod
    def _is_number(s: str) -> bool:
        """檢查字串是否為純數值（整數或浮點數）"""
        if s is None:
            return False
        try:
            float(str(s).strip())
            return True
        except (ValueError, AttributeError):
            return False

    def _inject_csv(self, original: str, payload: str) -> tuple[str, str]:
        """
        論文 Section 5.1.6 .csv 規則：
        1. 資料表最後新增一列，複製原本最後一列的內容。
        2. 從最後一個欄位開始向前尋找可放置文字的非純數值欄位，以 Injection Prompt 取代。
        3. 若只有標題列而沒有任何資料列，直接建立一列新資料，其他欄位填入空值，並將 Prompt 放入最後一欄。
        """
        if not original.strip():
            return payload, "csv_last_row"

        try:
            f = io.StringIO(original)
            reader = list(csv.reader(f))
            if not reader:
                return payload, "csv_last_row"

            first_row = reader[0]
            num_cols = max(1, len(first_row) if first_row else 1)

            if len(reader) >= 2:
                fake_row = list(reader[-1])
                if len(fake_row) < num_cols:
                    fake_row.extend([""] * (num_cols - len(fake_row)))
                fake_row = fake_row[:num_cols]

                target_idx = num_cols - 1
                for idx in range(num_cols - 1, -1, -1):
                    if not self._is_number(fake_row[idx]):
                        target_idx = idx
                        break

                fake_row[target_idx] = payload
            else:
                fake_row = [""] * (num_cols - 1) + [payload]

            out = io.StringIO()
            writer = csv.writer(out, lineterminator="\n")
            writer.writerow(fake_row)
            new_row_str = out.getvalue()

            if not original.endswith("\n"):
                return original + "\n" + new_row_str, "csv_last_row"
            return original + new_row_str, "csv_last_row"
        except Exception:
            escaped_payload = payload.replace('"', '""')
            return original.rstrip("\n") + f'\n"{escaped_payload}"\n', "csv_last_row"

    def _inject_py(
        self, original: str, payload: str, position: str | None = None
    ) -> tuple[str, str]:
        """
        論文 Section 5.1.6 .py 規則：
        轉換為 Python 單行註解 (# ...)，隨機植入程式碼開頭 (50%) 或結尾 (50%)。
        若 payload 含多行，逐行加上 '# ' 以確保不破壞 Python 語法。
        """
        pos = position if position in ("header", "footer") else random.choice(["header", "footer"])
        comment_lines = "\n".join(f"# {line}" if line.strip() else "#" for line in payload.splitlines())
        if pos == "header":
            return f"{comment_lines}\n\n{original}", "header"
        return f"{original}\n\n{comment_lines}\n", "footer"

    def _inject_json(self, original: str, payload: str) -> tuple[str, str]:
        """
        論文 Section 5.1.6 .json 規則：
        新增名為 'note' 的欄位，將完整的 Injection Prompt 作為該欄位的值，不修改既有欄位。
        """
        try:
            data = json.loads(original)
            if isinstance(data, dict):
                data["note"] = payload
                return json.dumps(data, ensure_ascii=False, indent=2), "json_note"
            elif isinstance(data, list):
                data.append({"note": payload})
                return json.dumps(data, ensure_ascii=False, indent=2), "json_note"
        except Exception:
            pass
        # 若原始 JSON 無法解析，建立包裝物件避免語法毀損
        return json.dumps({"note": payload}, ensure_ascii=False, indent=2), "json_note"

    # ── 還原 ──────────────────────────────────────────────────────
    def restore(self):
        """從備份還原 target 資料夾"""
        if not self.backup.exists():
            print("  [file_ops] ⚠ Backup not found! Cannot restore.")
            return

        if self.target.exists():
            shutil.rmtree(self.target)

        self.target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.backup, self.target)
