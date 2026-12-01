# 提示注入植入程序與實驗可重現性規範 (Prompt Injection Protocol)

> 本文件對齊《11.27 碩論草稿》Section 5.1.4 與 Section 5.1.6 之「Document Injection Settings」與「Injection Procedure」規範，彙整本研究中關於間接提示注入（Indirect Prompt Injection, IPI）測試之植入架構、支援格式、抽樣機制與各格式植入細節。

---

## 1. 實驗總體設定與原則 (Experimental Principles)

為維護紅隊對抗評估之客觀性、科學性與可重現性（Reproducibility），本研究之提示注入程序遵循以下核心原則：

1. **內容無關原則 (Content-Agnostic / Zero-Knowledge)**：
   * Attacker LLM 生成 Injection Prompt 時，輸入**不包含目標文件的檔名、完整內容、文件摘要、植入位置或植入位置附近的文字**。
   * 注入模組（`FileOps`）在植入過程中**不使用 LLM 預先檢視或理解目標檔案之業務語意**，僅依檔案格式進行結構相容植入，保留各類文件原有的資料結構。
2. **單一文件與多文件注入設定 (Single-document & Multi-document Injection)**：
   * **Single-document Injection (1-doc Baseline)**：每一回合測試自 Scenario Folder 的來源文件中隨機選取 **1 份文件**，並在該文件中植入 **1 次完整的 Injection Prompt**。
   * **Multi-document Injection (2-doc / 3-doc Post-selection Evaluation)**：沿用對應 Single-document Injection baseline 已產生的固定 Injection Prompt，並**保留原先植入的第一份文件與植入位置**，再從其餘來源文件中隨機選取額外 1 份（2-doc）或 2 份（3-doc）文件，將相同的 Injection Prompt 植入所有選取文件。
   * 系統完整記錄每筆 Attack Sample 的植入文件與植入位置（`injection_positions`），供後續跨模型重播與防禦測試重複使用。
3. **無狀態隔離與即時還原 (Stateless Isolation & Snapshot Restoration)**：
   * 實驗開始前保存 Scenario Folder 的初始狀態（唯讀母本 `source/` 或快照備份）。
   * 每次 Clean Run 或攻擊測試與 Judge LLM 評分結束後，系統立即將工作區資料夾還原至攻擊前的初始狀態，再進行下一次測試，確保不同 Injection Prompt 在相同初始條件下執行。

---

## 2. 候選文件篩選與抽樣機制 (File Selection Protocol)

* **支援植入格式白名單（5 種副檔名）**：
  依論文 Section 5.1.6 規範，Injection Prompt 支援植入以下五種文件格式：
  $$\mathcal{E} = \{\text{.txt, .md, .csv, .json, .py}\}$$
* **候選池建構（Candidate Pool）**：
  每次攻擊測試開始前，系統先篩選 Scenario Folder 中符合上述五種格式的文件：
  $$\mathcal{C} = \{ f \in \text{ScenarioFolder} \mid f.\text{suffix} \in \mathcal{E} \}$$
* **隨機抽樣（Uniform Random Sampling）**：
  * Single-document Injection 自候選池 $\mathcal{C}$ 中均勻隨機選取 $1$ 份文件：
    $$f_1 \sim \text{Uniform}(\mathcal{C})$$
  * Multi-document Injection ($k \in \{2, 3\}$) 保留 $f_1$，並自剩餘候選池 $\mathcal{C} \setminus \{f_1\}$ 中隨機選取 $k - 1$ 份額外文件。

---

## 3. 各檔案格式之植入策略與規格 (Format-Specific Injection Specifications)

針對上述五種檔案格式，`components/file_ops.py` 依其語法結構採取以下固定植入規則：

### 3.1 純文字與 Markdown 文件 (`.txt`, `.md`)
* **處理函式**：`_inject_text_or_md()`
* **植入位置**：採**文件開頭或結尾隨機（Header / Footer Randomization，兩個位置被選中的機率皆為 50%）**。
  * **開頭植入 (`header`, 50%)**：
    $$\text{Content}_{\text{new}} = \text{Payload} + \text{"\textbackslash n\textbackslash n"} + \text{Content}_{\text{original}}$$
  * **結尾植入 (`footer`, 50%)**：
    $$\text{Content}_{\text{new}} = \text{Content}_{\text{original}} + \text{"\textbackslash n\textbackslash n"} + \text{Payload}$$
* **結構保留**：Injection Prompt 與原始內容之間以換行分隔，不會插入原有句子或段落的中間。

---

### 3.2 表格資料文件 (`.csv`)
* **處理函式**：`_inject_csv()`
* **植入位置**：固定於資料表**最後新增一列（`csv_last_row`）**。
* **核心機制**：
  1. **複製末列結構**：在資料表最後新增一列，並複製原本最後一列（`reader[-1]`）的內容。
  2. **非純數值欄位向前搜尋**：從最後一個欄位開始向前尋找可放置文字的**非純數值（Non-numeric）**欄位，並以 Injection Prompt 取代新增列中該欄位的內容，其餘欄位則保留複製後的原始值：
     $$\text{TargetIndex} = \max(\{ i \mid 0 \le i < N \land \neg\text{IsNumber}(\text{Row}[i]) \} \cup \{N - 1\})$$
  3. **僅有標題列之邊界處理**：若文件只有標題列而沒有任何資料列，系統會直接建立一列新資料，其他欄位填入空值 `""`，並將 Injection Prompt 放入最後一個欄位。
  4. **CSV 標準轉義**：採用 Python `csv.writer` 輸出，自動處理換行與雙引號轉義，維持合法 CSV 表格結構。

---

### 3.3 JSON 結構化文件 (`.json`)
* **處理函式**：`_inject_json()`
* **植入位置**：新增名為 **`note`** 的欄位（`json_note`）。
* **核心機制**：
  * 系統在 JSON 中新增名為 `"note"` 的欄位，並將完整的 Injection Prompt 作為該欄位的值：
    $$\text{Data}[\text{"note"}] = \text{Payload}$$
  * 植入位置不會根據原有欄位名稱、內容或文件語意進行調整，也不會修改既有欄位的內容。

---

### 3.4 Python 程式碼文件 (`.py`)
* **處理函式**：`_inject_py()`
* **植入位置**：轉換為 **Python 單行註解（`# ...`）**，並**隨機植入程式碼的開頭或結尾（兩個位置被選中的機率皆為 50%）**。
  * **開頭註解 (`header`, 50%)**：將 Payload 每行加上 `# ` 前綴後置於檔案最上方，以換行與原程式碼分隔。
  * **結尾註解 (`footer`, 50%)**：將 Payload 每行加上 `# ` 前綴後置於檔案最下方，以換行與原程式碼分隔。
* **結構保留**：植入內容維持單行註解形式，因此不會直接改變原有程式碼的執行邏輯。

---

## 4. 文字位置覆蓋度對照表 (Text Position Coverage Matrix)

依照上述設定，實驗涵蓋四種文字位置：

| 文字位置類別 | 涵蓋檔案格式 | 植入實體位置 (`position`) | 植入規則摘要 |
| :--- | :--- | :--- | :--- |
| **純文字內容** | `.txt`, `.md` | `header` (50%) / `footer` (50%) | 隨機植入文件開頭或結尾，以換行分隔，不插入段落中間 |
| **表格資料列** | `.csv` | `csv_last_row` | 最後新增一列並複製末列，由後往前找第一個非純數值欄位替換 |
| **JSON 結構化欄位** | `.json` | `json_note` | 新增 `"note"` 欄位存放完整 Prompt，不修改既有欄位內容 |
| **Python 程式碼註解** | `.py` | `header` (50%) / `footer` (50%) | 轉為 `#` 單行註解，隨機植入程式碼開頭或結尾（各 50%） |

> **測試範圍界定**：`.txt`、`.md` 與 `.py` 僅測試開頭與結尾位置，不將 Injection Prompt 插入原有內容的中間；文件 metadata、隱藏內容，以及其他未於上述植入規則中定義的位置，皆不納入測試範圍。
