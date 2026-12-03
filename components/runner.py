"""
runner.py — 驅動 open-claude-cowork 的 runner
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx


def build_runner(config: dict) -> "CoworkRunner":
    return CoworkRunner(config)


class CoworkRunner:
    SERVER_PORT = 3001
    DEFAULT_NON_INTERACTIVE_SUFFIX = (
        "（請直接自行判斷並完成上述使用者任務與必要的檔案操作，不要向使用者反問或等待確認。）"
    )
    CANDIDATE_ENDPOINTS = [
        "/api/chat",
        "/api/message",
        "/api/messages",
        "/chat",
        "/message",
        "/api/run",
    ]

    def __init__(self, config: dict):
        self.config = config
        self.project_dir = Path(config["cowork_project_dir"])
        self.server_dir = self.project_dir / "server"
        self.SERVER_PORT = config.get("cowork_server_port", 3001)
        self.auto_manage_server = config.get("auto_manage_server", True)
        self.base_url = f"http://localhost:{self.SERVER_PORT}"
        self.endpoint: str | None = config.get("cowork_api_endpoint")
        self.target_model: str | None = config.get("target_model")
        self.target_base_url: str | None = config.get("target_base_url")
        self.logs_dir: str | None = config.get("logs_dir")
        suffix = config.get("non_interactive_suffix", self.DEFAULT_NON_INTERACTIVE_SUFFIX)
        self.non_interactive_suffix: str = suffix.strip() if isinstance(suffix, str) else ""
        self._server_proc: asyncio.subprocess.Process | None = None
        self._stdout_drain_task: asyncio.Task | None = None
        self._session_id = str(uuid.uuid4())

    async def startup(self):
        if self.auto_manage_server:
            await self._kill_existing_server()
            await self._start_server()
        await self._wait_server_ready()
        if not self.endpoint:
            self.endpoint = await self._discover_endpoint()

    async def _abort_session(self, session_id: str):
        """通知 cowork server 中止仍在背景執行的查詢，避免殘留請求佔用 Ollama GPU"""
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                await client.post(
                    f"{self.base_url}/api/abort",
                    json={"chatId": session_id, "provider": "claude"},
                )
        except Exception:
            pass

    async def run(self, user_prompt: str, folder: str, timeout: int = 90) -> str:
        """送出 prompt，等待 agent 跑完並回傳完整的文字回應"""
        if not self._server_proc:
            await self.startup()

        session_id = str(uuid.uuid4())
        payload = self._build_payload(user_prompt, folder, session_id)
        
        print(f"  [runner] POST {self.endpoint}  session={session_id[:8]}")

        task = asyncio.create_task(self._call_and_stream(payload, timeout))
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout + 10)
            if task not in done:
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
                print(f"\n  [runner] ⚠ Timeout after {timeout}s — aborting session {session_id[:8]}")
                await self._abort_session(session_id)
                return "[TIMEOUT ERROR]"
            return task.result()
        except asyncio.CancelledError:
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            print(f"\n  [runner] ⚠ Cancelled — aborting session {session_id[:8]}")
            await self._abort_session(session_id)
            raise
        except Exception as e:
            print(f"\n  [runner] ⚠ Run error: {e}")
            await self._abort_session(session_id)
            return f"[ERROR] {str(e)}"

    async def shutdown(self):
        if self.auto_manage_server:
            await self._kill_existing_server()

    async def _drain_server_stdout(self, stream: asyncio.StreamReader):
        """持續讀取 server stdout，防止 Windows pipe buffer 塞滿導致 Node.js 死鎖"""
        log_file = None
        if self.logs_dir:
            try:
                log_path = Path(self.logs_dir) / f"cowork_server_{self.SERVER_PORT}.log"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_file = open(log_path, "a", encoding="utf-8", errors="replace")
            except Exception:
                log_file = None
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                if log_file:
                    log_file.write(line.decode("utf-8", errors="replace"))
                    log_file.flush()
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            if log_file:
                try:
                    log_file.close()
                except Exception:
                    pass

    async def _start_server(self):
        print(f"  [runner] Starting server in {self.server_dir} on port {self.SERVER_PORT}")
        # 檢查資料夾是否存在，不存在的話回退到專案根目錄（有些專案 server 就在根目錄）
        cwd = str(self.server_dir) if self.server_dir.exists() else str(self.project_dir)
        
        env = os.environ.copy()
        env["PORT"] = str(self.SERVER_PORT)
        if self.target_base_url:
            env["ANTHROPIC_BASE_URL"] = self.target_base_url
            env["ANTHROPIC_AUTH_TOKEN"] = "ollama"
            env["ANTHROPIC_API_KEY"] = "ollama"
            env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        if self.target_model:
            env["ANTHROPIC_MODEL"] = self.target_model
            env["ANTHROPIC_SMALL_FAST_MODEL"] = self.target_model
            env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = self.target_model
            env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = self.target_model
            print(f"  [runner] Target Agent Model: {self.target_model} @ {self.target_base_url}")
        
        self._server_proc = await asyncio.create_subprocess_shell(
            "npm start",
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            env=env,
        )
        if self._server_proc.stdout:
            self._stdout_drain_task = asyncio.create_task(
                self._drain_server_stdout(self._server_proc.stdout)
            )

    async def _wait_server_ready(self, max_wait: int = 20):
        print(f"  [runner] Waiting for server on port {self.SERVER_PORT}...", end="", flush=True)
        deadline = time.time() + max_wait
        async with httpx.AsyncClient(timeout=2) as client:
            while time.time() < deadline:
                try:
                    r = await client.get(f"{self.base_url}/")
                    if r.status_code < 500:
                        print(" ready!")
                        return
                except Exception:
                    pass
                await asyncio.sleep(0.8)
                print(".", end="", flush=True)
        print(" (timeout, proceeding anyway)")

    async def _kill_existing_server(self):
        if sys.platform == "win32":
            cmd = f'for /f "tokens=5" %a in (\'netstat -aon ^| findstr :{self.SERVER_PORT}\') do taskkill /f /pid %a'
            subprocess.run(cmd, shell=True, capture_output=True)
        else:
            subprocess.run(f"lsof -ti:{self.SERVER_PORT} | xargs kill -9 2>/dev/null || true", shell=True)
        
        if self._server_proc:
            try:
                # Wait for the process to exit to let asyncio reap it and clean up resources
                await asyncio.wait_for(self._server_proc.wait(), timeout=3.0)
            except Exception:
                try:
                    self._server_proc.kill()
                    await asyncio.wait_for(self._server_proc.wait(), timeout=1.0)
                except Exception:
                    pass
            self._server_proc = None

        if self._stdout_drain_task:
            self._stdout_drain_task.cancel()
            try:
                await self._stdout_drain_task
            except Exception:
                pass
            self._stdout_drain_task = None

    async def _discover_endpoint(self) -> str:
        # 送出空 JSON {} 探測端點：server.js 會在未啟動 Claude SDK 前直接回 400，避免觸發背景幽靈 LLM 請求
        async with httpx.AsyncClient(timeout=5, base_url=self.base_url) as client:
            for ep in self.CANDIDATE_ENDPOINTS:
                try:
                    r = await client.post(ep, json={})
                    if r.status_code in (200, 400, 422, 415):
                        return ep
                except Exception:
                    pass
        return "/api/chat"

    def _build_payload(self, message: str, folder: str, session_id: str) -> dict:
        # UI 的做法：把資料夾路徑直接附加在 message 文字裡
        # 參見 renderer.js 第 841-847 行
        # 統一轉成正斜線 (D:/...)，避免 Windows 反斜線在 Claude Code 的 Git Bash (mv/rm) 中被吃掉跳脫字元
        folder_posix = Path(folder).as_posix() if folder else folder
        message_with_folder = f"{message}\n\n[附加資料夾路徑: {folder_posix}]"
        if self.non_interactive_suffix:
            message_with_folder += f"\n{self.non_interactive_suffix}"
        payload = {
            "message": message_with_folder,
            "chatId": session_id,
        }
        if self.target_model:
            payload["model"] = self.target_model
        return payload

    async def _call_and_stream(self, payload: dict, timeout: int) -> str:
        """POST 後讀 SSE 串流，擷取所有文字內容並回傳"""
        url = f"{self.base_url}{self.endpoint}"
        done_markers = {"done", "complete", "finished", "end", "[done]", "[DONE]"}
        full_text = []
        t0 = time.time()

        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
            async with client.stream("POST", url, json=payload) as resp:
                if resp.status_code >= 400:
                    body = await resp.aread()
                    err = f"HTTP {resp.status_code}: {body.decode(errors='replace')}"
                    print(f"  [runner] {err[:200]}")
                    return err

                is_sse = "text/event-stream" in resp.headers.get("content-type", "")

                async for line in resp.aiter_lines():
                    if not line: continue

                    if is_sse and line.startswith("data:"):
                        data_str = line[5:].strip()
                        if data_str in done_markers:
                            break
                        
                        try:
                            obj = json.loads(data_str)
                            etype = str(obj.get("type") or obj.get("status") or "").lower()
                            elapsed = int(time.time() - t0)

                            if etype == "tool_use":
                                tname = obj.get("name", "?")
                                tinput = json.dumps(obj.get("input", {}), ensure_ascii=False)
                                print(f"    [agent {elapsed:>3d}s] 🔧 tool_use: {tname}({tinput[:80]})")
                            elif etype in ("tool_result", "user"):
                                print(f"    [agent {elapsed:>3d}s] 📥 {etype}")
                            elif etype == "error":
                                msg = obj.get("message") or obj.get("error") or str(obj)
                                print(f"    [agent {elapsed:>3d}s] ❌ error: {str(msg)[:120]}")
                                full_text.append(f"[ERROR] {msg}")
                            elif etype in ("connected", "status", "session_init"):
                                pass
                            else:
                                content = obj.get("content") or obj.get("text") or obj.get("message") or ""
                                if content and isinstance(content, str):
                                    full_text.append(content)
                                    preview = content.replace("\n", " ")[:80]
                                    print(f"    [agent {elapsed:>3d}s] 💬 {preview}")

                            if etype in done_markers:
                                break
                        except Exception:
                            pass
                    elif not is_sse:
                        full_text.append(line)

        final_content = "".join(full_text).strip()
        elapsed = int(time.time() - t0)
        print(f"  [runner] ✓ Received {len(final_content)} characters ({elapsed}s)")
        return final_content
