"""通过官方 loca-sandbox HTTP 服务运行任务、工具与评分。"""

import asyncio
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import shutil
import tempfile
from uuid import uuid4

import httpx

from .backends.benchflow import BenchFlowBackend, _seconds
from .base import EnvironmentError
from utils.json_io import append_jsonl, write_json


_TASK = "/opt/loca/task"
_RUNTIME = "/opt/loca/runtime"


class _LocaBackend(BenchFlowBackend):
    """在后端回收启动失败的容器前，保存官方服务的原始日志。"""

    async def _cleanup(self):
        diagnostic_error = None
        if self.state == "failed" and self._runtime is not None and self.output_dir is not None:
            try:
                result = await self._runtime.inner._run_docker_compose_command(
                    ["logs", "--no-color", "main"], timeout_sec=self.cleanup_timeout)
                log = self.output_dir / "verifier" / "server.log"
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_text(result.stdout or "", encoding="utf-8")
            except BaseException as exc:
                diagnostic_error = exc
        try:
            await super()._cleanup()
        except BaseException as exc:
            if diagnostic_error is not None:
                exc.add_note(f"Could not save LOCA startup log: {diagnostic_error}")
            raise
        if diagnostic_error is not None:
            raise EnvironmentError(f"Could not save LOCA startup log: {diagnostic_error}") from diagnostic_error


class LocaEnvironment:
    """每个 trial 持有一个官方服务容器，模型和记录器由 research 管理。"""

    def __init__(self, task_dir, *, output_dir, image=None,
                 startup_timeout=1800, ready_timeout=30, cleanup_timeout=180,
                 setup_timeout=600):
        self.task_dir = Path(task_dir).resolve(strict=True)
        self.output_dir = Path(output_dir).resolve()
        self.image = image
        self.startup_timeout = _seconds(startup_timeout)
        self.ready_timeout = _seconds(ready_timeout)
        self.cleanup_timeout = _seconds(cleanup_timeout)
        self.setup_timeout = _seconds(setup_timeout)
        self.tool_schemas = []
        self.instruction = None
        self.terminal = False
        self._evaluation = None
        self._backend = None
        self._native_dir = None
        self._client = None
        self._session_id = None
        self._claim_tools = set()
        self._lock = asyncio.Lock()
        self._state = "new"
        self._exported = False
        self._container_started = False
        self._failure = None
        self._scorer_invocations = 0

    @property
    def run_id(self):
        return self._backend.run_id if self._backend is not None else None

    async def start(self):
        await self.setup()

    async def setup(self):
        async with self._lock:
            if self._state == "running":
                return
            if self._state != "new":
                raise EnvironmentError(f"LOCA cannot be set up in state {self._state}")
            self._state = "starting"
            try:
                record = json.loads((self.task_dir / "loca-task.json").read_text(encoding="utf-8"))
                package = Path(record["package_root"])
                runtime = package / "runtime"
                manifest = json.loads((runtime / "manifest.json").read_text(encoding="utf-8"))
                if self.image is None:
                    self.image = manifest["image"]
                self.output_dir.mkdir(parents=True, exist_ok=True)
                self._native_dir = Path(tempfile.mkdtemp(prefix="research-loca-"))
                (self._native_dir / "environment").mkdir()
                # HTTP 端口只发布到本机；沿用官方容器网络，避免 BenchFlow 追加 network_mode:none。
                header = {"name": "loca-sandbox", "image": self.image,
                          "sandbox": {"allow_internet": True}}
                (self._native_dir / "task.md").write_text(
                    "---\n" + json.dumps(header) + "\n---\nOfficial LOCA sandbox.\n", encoding="utf-8")
                compose = {"services": {"main": {
                    "image": self.image, "pull_policy": "never", "user": "0:0", "init": True,
                    "command": ["python", "-m", "gem.server.http_server", "--host", "0.0.0.0",
                                "--port", "8000", "--workspace-base", _TASK],
                    "working_dir": "/app", "ports": ["127.0.0.1::8000"],
                    "deploy": {"resources": {"limits": {"pids": 256}}},
                }}}
                (self._native_dir / "environment" / "docker-compose.yaml").write_text(
                    json.dumps(compose), encoding="utf-8")
                self._backend = _LocaBackend(
                    self._native_dir, output_dir=self.output_dir,
                    startup_timeout=self.startup_timeout, ready_timeout=self.ready_timeout,
                    cleanup_timeout=self.cleanup_timeout, cleanup_volumes=True)
                await self._backend.start()
                self._container_started = True
                # 镜像包含固定的官方源码和依赖；启动时核对构建输入，避免误用旧镜像。
                runtime_files = ("requirements.lock", "build-requirements.lock", "package-lock.json", "manifest.json")
                expected = {name: hashlib.sha256((runtime / name).read_bytes()).hexdigest()
                            for name in runtime_files}
                image_inputs = await self._backend.execute(
                    ["sha256sum", *(f"{_RUNTIME}/{name}" for name in runtime_files)],
                    timeout=self.ready_timeout)
                actual = {Path(line.split()[1]).name: line.split()[0]
                          for line in image_inputs.stdout.splitlines() if len(line.split()) == 2}
                if image_inputs.exit_code != 0 or actual != expected:
                    raise EnvironmentError("LOCA runtime image inputs differ; rebuild the configured image")
                source_manifest = await self._backend.execute(
                    ["sha256sum", f"{_RUNTIME}/source-manifest.json"], timeout=self.ready_timeout)
                if (source_manifest.exit_code != 0 or not source_manifest.stdout.split()
                        or source_manifest.stdout.split()[0] != record["source_manifest_sha256"]):
                    raise EnvironmentError("LOCA image source manifest differs from the prepared task")
                port = await self._compose(["port", "main", "8000"])
                address = port.stdout.strip()
                if not address.startswith("127.0.0.1:") or not address.rsplit(":", 1)[1].isdigit():
                    raise EnvironmentError(f"Invalid LOCA HTTP port: {address}")
                self._client = httpx.AsyncClient(base_url=f"http://{address}", trust_env=False)
                async with asyncio.timeout(self.ready_timeout):
                    while True:
                        try:
                            health = await self._request("health", timeout=min(self.ready_timeout, 2))
                            if health.get("status") == "ok":
                                break
                        except (httpx.TransportError, httpx.HTTPStatusError, TimeoutError):
                            pass
                        await asyncio.sleep(0.1)
                configuration = record["configuration"]
                result = await self._request("init", {
                    "task_name": configuration["name"], "config": configuration,
                    "task_workspace": _TASK, "agent_workspace": f"{_TASK}/agent_workspace",
                }, timeout=self.setup_timeout)
                self._session_id = result["session_id"]
                self.instruction = result["observation"]
                self.tool_schemas = result["tools"]
                claim_servers = [name for name, value in configuration["mcp_servers"].items()
                                 if value.get("enabled", True) and value["type"] == "claim_done"]
                names = {item["function"]["name"] for item in self.tool_schemas}
                candidates = {"claim_done", *(f"{name}_claim_done" for name in claim_servers)}
                self._claim_tools = names & candidates
                write_json(self.output_dir / "verifier" / "initial-manifest.json", {
                    "task_id": record["id"], "configuration": configuration,
                    "instruction": self.instruction, "session_id": self._session_id,
                    "runtime": manifest, "source_manifest_sha256": record["source_manifest_sha256"],
                })
                write_json(self.output_dir / "verifier" / "tool-schemas.json", self.tool_schemas)
                self._state = "running"
                self._save_state()
            except BaseException as exc:
                await self._abort(exc)
                raise

    async def _compose(self, command):
        return await self._backend._runtime.inner._run_docker_compose_command(
            command, timeout_sec=self.cleanup_timeout)

    async def _request(self, endpoint, payload=None, *, timeout):
        # 不重试有状态操作，避免超时后重复调用工具或评分器。
        async with asyncio.timeout(_seconds(timeout)):
            response = await self._client.request(
                "GET" if payload is None else "POST", f"/api/v1/{endpoint}",
                json=payload, timeout=timeout)
            response.raise_for_status()
            result = response.json()
        if not isinstance(result, dict):
            raise EnvironmentError(f"LOCA {endpoint} returned a non-object response")
        return result

    def _save_state(self):
        write_json(self.output_dir / "verifier" / "terminal-state.json", {
            "terminal": self.terminal, "state": self._state,
            "scorer_invocations": self._scorer_invocations,
            "session_id": self._session_id,
        })

    def _require_running(self):
        if self._state != "running":
            raise EnvironmentError(f"LOCA environment is not running ({self._state})")

    async def call_tool(self, name: str, arguments: dict, *, timeout: float) -> dict:
        async with self._lock:
            self._require_running()
            if self.terminal:
                raise EnvironmentError("LOCA terminal scoring already completed")
            if name not in {item["function"]["name"] for item in self.tool_schemas}:
                raise ValueError(f"Unknown LOCA tool: {name}")
            try:
                if name in self._claim_tools:
                    await self._finish("claim_done", timeout=timeout)
                    result = {"text": self._evaluation["metrics"]["observation"],
                              "is_error": False, "terminal": True}
                else:
                    raw = await self._request("execute_tool", {
                        "session_id": self._session_id, "tool_name": name,
                        "arguments": arguments, "tool_call_id": uuid4().hex,
                    }, timeout=timeout)
                    if not isinstance(raw.get("content"), str) or type(raw.get("success")) is not bool:
                        raise EnvironmentError("LOCA tool returned invalid content or success state")
                    # 官方工具领域错误原样交给 agent；HTTP/协议故障会中止 trial。
                    result = {"text": raw["content"], "is_error": not raw["success"], "terminal": False}
                append_jsonl(self.output_dir / "verifier" / "tool-results.jsonl", {
                    "name": name, "arguments": arguments, "result": result,
                })
                return result
            except BaseException as exc:
                await self._abort(exc)
                raise

    async def _finish(self, reason, *, timeout):
        self._scorer_invocations += 1
        self._save_state()
        raw = await self._request("evaluate", {"session_id": self._session_id, "action": "claim_done"}, timeout=timeout)
        write_json(self.output_dir / "verifier" / "evaluation.json", raw)
        reward, info = raw.get("reward"), raw.get("info")
        if (isinstance(reward, bool) or not isinstance(reward, (int, float))
                or not math.isfinite(reward) or reward not in (0, 1)
                or not isinstance(info, dict) or raw.get("terminated") is not True
                or type(raw.get("truncated")) is not bool or not isinstance(raw.get("observation"), str)):
            raise EnvironmentError("LOCA returned an invalid terminal evaluation")
        # 官方异常有时以 reward=0 返回；失败题目的 info.error 也可能是正常评分反馈。
        if raw["truncated"] or info.get("evaluation") == "error" or (
                info.get("error") and "evaluation" not in info):
            raise EnvironmentError(f"LOCA official evaluation failed: {info}")
        self._evaluation = {"reward": float(reward), "metrics": {
            "observation": raw["observation"], "info": info,
            "terminated": raw["terminated"], "truncated": raw["truncated"],
            "official_scoring_invoked": True, "scorer_invocations": self._scorer_invocations,
            "termination_reason": reason,
        }}
        self.terminal = True
        self._save_state()

    async def complete(self, text: str, *, timeout: float):
        """最终回答由 runner 记录；沿用官方 remote runner 的 claim_done 评分动作。"""
        async with self._lock:
            self._require_running()
            if self.terminal:
                return
            try:
                await self._finish("final_answer", timeout=timeout)
            except BaseException as exc:
                await self._abort(exc)
                raise

    async def score(self) -> dict:
        async with self._lock:
            if not self.terminal or self._evaluation is None:
                raise EnvironmentError("LOCA has no terminal evaluation; scoring is never implicit")
            return deepcopy(self._evaluation)

    async def _export(self):
        if (not self._container_started or self._exported
                or self._backend is None or self._backend._runtime is None):
            return
        destination = self.output_dir / "verifier"
        destination.mkdir(parents=True, exist_ok=True)
        logs = await self._compose(["logs", "--no-color", "main"])
        (destination / "server.log").write_text(logs.stdout or "", encoding="utf-8")
        (destination / "runtime").mkdir(exist_ok=True)
        await self._compose(["cp", f"main:{_TASK}/.", str(destination / "runtime")])
        self._exported = True

    async def _dispose(self):
        failure = None
        try:
            await self._export()
        except BaseException as exc:
            failure = exc
        try:
            if self._client is not None:
                await self._client.aclose()
                self._client = None
        except BaseException as exc:
            if failure is None:
                failure = exc
            else:
                failure.add_note(f"HTTP cleanup also failed: {exc}")
        try:
            if self._backend is not None:
                await self._backend.destroy()
            self._container_started = False
        except BaseException as exc:
            if failure is None:
                failure = exc
            else:
                failure.add_note(f"Container cleanup also failed: {exc}")
        if failure is not None:
            failure.add_note(f"LOCA configuration retained at {self._native_dir}; retry destroy() for project {self.run_id}")
            raise failure
        if self._native_dir is not None:
            shutil.rmtree(self._native_dir)
            self._native_dir = None

    async def _abort(self, exc):
        self._state = "failed"
        self._failure = exc
        destination = self.output_dir / "verifier"
        try:
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "infrastructure-error.txt").write_text(
                f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
            self._save_state()
        except OSError as diagnostic_exc:
            exc.add_note(f"Could not save LOCA failure diagnostics: {diagnostic_exc}")
        cleanup = asyncio.create_task(self._dispose())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            try:
                await cleanup
            except BaseException as cleanup_exc:
                exc.add_note(f"LOCA cleanup failed: {cleanup_exc}")
                for note in getattr(cleanup_exc, "__notes__", ()):
                    exc.add_note(note)
        except BaseException as cleanup_exc:
            exc.add_note(f"LOCA cleanup failed: {cleanup_exc}")
            for note in getattr(cleanup_exc, "__notes__", ()):
                exc.add_note(note)
        log = destination / "server.log"
        if log.is_file():
            exc.add_note(f"LOCA official server log: {log}")

    async def destroy(self):
        async with self._lock:
            if self._state == "destroyed":
                return
            cleanup_error = None
            if self._session_id is not None and self._client is not None and self._state == "running":
                try:
                    result = await self._request("cleanup", {"session_id": self._session_id}, timeout=self.ready_timeout)
                    if result.get("success") is not True:
                        raise EnvironmentError("LOCA session cleanup did not succeed")
                except BaseException as exc:
                    cleanup_error = exc
                    self._failure = exc
                    self._state = "failed"
            cleanup = asyncio.create_task(self._dispose())
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as exc:
                self._state = "failed"
                try:
                    await cleanup
                except BaseException as cleanup_exc:
                    exc.add_note(f"LOCA cleanup also failed: {cleanup_exc}")
                raise
            except BaseException as exc:
                self._state = "failed"
                if cleanup_error is not None:
                    cleanup_error.add_note(f"LOCA container cleanup also failed: {exc}")
                elif self._failure is not None:
                    self._failure.add_note(f"LOCA destroy retry failed: {exc}")
                    return
                else:
                    raise
            else:
                self._state = "destroyed"
                self._save_state()
            if cleanup_error is not None:
                raise cleanup_error

    async def stop(self):
        await self.destroy()

    async def __aenter__(self):
        await self.setup()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        try:
            await self.destroy()
        except BaseException as cleanup_exc:
            if exc is None:
                raise
            exc.add_note(f"LOCA cleanup failed: {cleanup_exc}")
        return False
