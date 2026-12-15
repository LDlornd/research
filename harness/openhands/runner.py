"""使用显式选择的本地工具实现运行一个 OpenHands 任务。"""

import asyncio
from collections import Counter
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import time

from environment.base import Environment
from harness.base import AgentResult, task_prompt
from harness.diagnostics import RunDiagnostics
from harness.model_config import require_sampling
from harness.runner import load_function
from utils.json_io import append_jsonl, redact, write_json
from tools.output_archive import OutputArchive


def _record_http_400(error, path, steps, key):
    # LiteLLM 可能在外层异常上补一个空的 400 响应，优先取底层的实际响应。
    seen = set()
    current = error
    response = request_id = data = None
    found = False
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        candidate = getattr(current, "response", None)
        if getattr(current, "status_code", None) == 400 or getattr(candidate, "status_code", None) == 400:
            found = True
            request_id = getattr(current, "request_id", None) or request_id
            data = getattr(current, "body", None) or data
            if getattr(candidate, "status_code", None) == 400:
                request = getattr(candidate, "_request", None)
                if str(getattr(request, "url", "")) != "https://litellm.ai":
                    response = candidate
        current = current.__cause__ or current.__context__
    if not found:
        return

    body = None
    if response is not None:
        headers = response.headers
        request_id = headers.get("x-request-id") or headers.get("request-id") or request_id
        try:
            body = response.text
        except RuntimeError:  # 流式响应尚未读取，不能在异常处理时再次发起读取。
            pass
        if body:
            try:
                data = json.loads(body)
            except ValueError:
                pass
    message = None
    if isinstance(data, dict):
        detail = data.get("error", data)
        request_id = request_id or data.get("request_id")
        if isinstance(detail, dict):
            request_id = request_id or detail.get("request_id")
            message = detail.get("message")
        elif isinstance(detail, str):
            message = detail
    append_jsonl(path, redact({
        "time": time.time_ns() // 1_000_000, "status_code": 400,
        "main_step": steps.completed() + 1, "request_id": request_id,
        "body": body, "message": message or str(error),
    }, key))


def _context_overflow(error: Exception) -> bool:
    from openhands.sdk.llm.exceptions import is_context_window_exceeded

    # ConversationRunError 保留了原始模型异常。
    seen = set()
    while isinstance(error, Exception) and id(error) not in seen:
        seen.add(id(error))
        if is_context_window_exceeded(error):
            return True
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return False


async def execute(*, instruction: str, model: dict,
                    environment: Environment | None = None, tools=None,
                    output_dir: str | Path | None = None,
                    workspace: str | Path | None = None,
                    timeout_sec: float | None = 900,
                    skill_catalog: list[dict[str, str]] | None = None,
                    recorder=None, max_iterations: int = 500,
                    max_main_steps: int | None = None,
                    tool_timeout_sec: float = 120,
                    max_output_chars: int = 20000,
                    system_message_suffix: str | None = None,
                    compression_interval: int | None = None,
                    tools_factory: str | None = None,
                    record_context_tokens: bool = False) -> AgentResult:
    """执行任务，不依赖数据集或评估上下文。

    tools 为显式指定的共用工具名称列表；传入 environment 可将环境工具
    绑定到任务容器。独立调用方也可传入已有的 SDK Tool 定义。
    原生运行选项通过普通关键字参数传入。
    环境和记录器的生命周期由调用方管理。记录器在线程中使用同步 run API，
    默认流程使用 SDK 的 arun()。output_dir 启用原生事件和结果产物；
    timeout_sec=None 禁用智能体总时限，其覆盖值由公共入口解析。
    系统提示词保留 SDK 默认内容；system_message_suffix 可追加实验专用提示。
    max_main_steps 在同一响应的工具结果全部返回后截止，独立于 SDK 循环上限。
    compression_interval 为正整数时启用固定主模型步数压缩；None 不启用压缩。
    record_context_tokens 启用参考 tokenizer 的上下文计数，记录写入现有 events.jsonl。
    tools_factory 显式选择动态工具工厂，返回 (Tool 列表, 名称集合, 执行通道)；
    与非空 tools 互斥。通道提供 on_event、complete、drain 和失败/终态信息。
    工厂接收当前原生 llm，可在本会话内绑定消息序列化策略。
    """
    require_sampling(model, "max_output_tokens")
    from openhands.sdk import Agent, AgentContext, Conversation, LLM
    from openhands.sdk.tool import Tool
    from openhands.sdk.event import ObservationEvent
    from openhands.sdk.conversation.state import ConversationExecutionStatus
    from harness.openhands.compression import MainStepCounter
    from tools.openhands.observation import EnvironmentObservation
    from tools.loader import ENVIRONMENT_TOOLS, load_tools

    # SDK 会话参数和本地 shell 限制缺少这些值校验。
    for name, value in (("max_iterations", max_iterations), ("max_output_chars", max_output_chars)):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} 必须为正整数")
    if max_main_steps is not None and (type(max_main_steps) is not int or max_main_steps < 1):
        raise ValueError("max_main_steps 必须为正整数或 None")
    if (isinstance(tool_timeout_sec, bool) or not isinstance(tool_timeout_sec, (int, float))
            or not math.isfinite(tool_timeout_sec) or tool_timeout_sec <= 0):
        raise ValueError("tool_timeout_sec 必须为有限正数")
    if system_message_suffix is not None and (
            not isinstance(system_message_suffix, str) or not system_message_suffix.strip()):
        raise ValueError("system_message_suffix 必须为非空字符串或 None")
    if compression_interval is not None and (
            type(compression_interval) is not int or compression_interval < 1):
        raise ValueError("compression_interval 必须为正整数或 None")
    if type(record_context_tokens) is not bool:
        raise TypeError("record_context_tokens 必须为布尔值")
    if record_context_tokens and output_dir is None:
        raise ValueError("record_context_tokens 需要 output_dir 保存可重算记录")
    if tools_factory is not None:
        if environment is None or output_dir is None:
            raise ValueError("动态工具需要 environment 和 output_dir")
        if tools not in (None, []):
            raise ValueError("tools_factory 与非空 tools 互斥")
        if not isinstance(tools_factory, str):
            raise TypeError("tools_factory 必须为 module:function 引用")

    if environment is None and tools is None:
        raise ValueError("请传入 environment 或显式指定 tools")
    if environment is not None and output_dir is None:
        raise ValueError("容器运行需要 output_dir 来存放独立工作区")
    selected = ([] if tools_factory is not None else list(ENVIRONMENT_TOOLS)) if tools is None else tools
    if not isinstance(selected, (list, tuple)):
        raise TypeError("tools 必须为工具名称列表或 SDK Tool 定义列表")
    by_name = all(isinstance(tool, str) for tool in selected)
    if not by_name and (environment is not None or not all(isinstance(tool, Tool) for tool in selected)):
        raise TypeError("容器工具需使用工具名称；独立工具可使用 SDK Tool 定义")

    model_kwargs = dict(model)
    key_name = model_kwargs.pop("api_key_env")
    key = os.environ[key_name]
    if not key:
        raise ValueError(f"模型凭据环境变量为空：{key_name}")
    llm = LLM(**model_kwargs, api_key=key)
    agent_dir = Path(output_dir) if output_dir is not None else None
    if agent_dir is not None:
        agent_dir.mkdir(parents=True, exist_ok=True)
    output_archive = OutputArchive(agent_dir / "tool-calls.jsonl") if agent_dir is not None else None
    budget = timeout_sec
    executor = None
    if tools_factory is not None:
        tool_specs, expected_names, executor = load_function(tools_factory)(
            environment=environment, loop=asyncio.get_running_loop(), llm=llm,
            deadline=time.monotonic() + budget if budget is not None else float("inf"),
            timeout=tool_timeout_sec, log_path=agent_dir / "tool-calls.jsonl",
        )
        if (not isinstance(tool_specs, list) or not all(isinstance(tool, Tool) for tool in tool_specs)
                or not isinstance(expected_names, set)):
            raise TypeError("动态工具工厂必须返回 Tool 列表、名称集合和执行通道")
    elif environment is not None:
        from tools.openhands.terminal import ShellExecutor

        executor = ShellExecutor(
            environment, asyncio.get_running_loop(),
            deadline=time.monotonic() + budget if budget is not None else float("inf"),
            timeout=tool_timeout_sec, output_chars=max_output_chars,
            log_path=agent_dir / "tool-calls.jsonl",
        )
    if tools_factory is None:
        expected_names = set(selected) if by_name else None
        tool_specs = load_tools("openhands", selected, executor=executor) if by_name else list(selected)
    agent_context = None
    if system_message_suffix is not None:
        agent_context = AgentContext(
            system_message_suffix=system_message_suffix, current_datetime=None,
        )
    prompt = task_prompt(instruction, skill_catalog)
    condenser = None
    agent_options = {"condenser": None}
    steps = MainStepCounter() if max_main_steps is not None else None
    limit_reached = False
    if compression_interval is not None:
        from harness.openhands.compression import FixedIntervalCondenser

        summary_model = {**model_kwargs, "usage_id": "compression"}
        condenser = FixedIntervalCondenser(
            llm=LLM(**summary_model, api_key=key), task=prompt, interval=compression_interval,
        )
        if output_archive is not None:
            condenser.bind_output_archive(output_archive)
        agent_options["condenser"] = condenser
    token_meter = None
    if record_context_tokens:
        from harness.openhands.token_context import TokenContextCondenser

        token_meter = TokenContextCondenser(delegate=condenser)
        token_meter.configure(agent_dir / "events.jsonl", model["model"], lambda value: redact(value, key))
        if condenser is not None:
            condenser.bind_token_recorder(token_meter)
        agent_options["condenser"] = token_meter
    agent = Agent(llm=llm, tools=tool_specs, tool_concurrency_limit=1,
                  include_default_tools=[], agent_context=agent_context, **agent_options)
    result = AgentResult(final_response="", finish_reason="error", model_parameters={
        "max_output_tokens": llm.max_output_tokens,
        "reasoning_effort": llm.reasoning_effort,
    })
    diagnostics = RunDiagnostics(agent_dir, sanitize=lambda value: redact(value, key))
    if agent_dir is not None and steps is not None and llm.api_mode == "chat":
        # 在 SDK 处理重试和溢出前逐次记录，只绑定本次运行的主模型。
        transport = llm._transport_call
        atransport = llm._atransport_call

        @contextmanager
        def record_errors():
            try:
                yield
            except Exception as exc:
                with diagnostics.stage("http-errors.jsonl"):
                    _record_http_400(exc, agent_dir / "http-errors.jsonl", steps, key)
                raise

        def send(**kwargs):
            with record_errors():
                return transport(**kwargs)

        async def asend(**kwargs):
            with record_errors():
                return await atransport(**kwargs)

        object.__setattr__(llm, "_transport_call", send)
        object.__setattr__(llm, "_atransport_call", asend)

    error_codes = []
    calls_by_tool = Counter()
    tool_snapshot = None

    def check_tools():
        nonlocal tool_snapshot
        actual = set(agent.tools_map)
        if expected_names is not None and actual != expected_names:
            raise ValueError(
                f"OpenHands 工具列表与配置不一致："
                f"多余项={sorted(actual - expected_names)}，缺失项={sorted(expected_names - actual)}"
            )
        if tool_snapshot is None:
            tool_snapshot = {
                "configured": selected if by_name else None,
                "factory": tools_factory,
                "tools": [{
                    "name": tool.name,
                    "implementation": f"{type(tool).__module__}:{type(tool).__name__}",
                    "schema": tool.to_openai_tool(),
                } for tool in agent.tools_map.values()],
            }
            if agent_dir is not None:
                write_json(agent_dir / "tools.json", redact(tool_snapshot, key))

    def on_event(event):
        nonlocal limit_reached
        if (output_archive is not None and isinstance(event, ObservationEvent)
                and isinstance(event.observation, EnvironmentObservation)
                and event.observation.environment_call_index is not None):
            output_archive.link(
                event.tool_call_id, event.observation.environment_call_index, event.tool_name,
            )
        if condenser is not None:
            condenser.observe(event)
        if token_meter is not None:
            token_meter.observe(event)
        if type(event).__name__ == "SystemPromptEvent":
            check_tools()
            if token_meter is not None:
                token_meter.bind_tools(agent.tools_map.values())
        raw = event.model_dump(mode="json")
        # SDK 事件有助于分析；即使服务提供方将注入的凭据
        # 嵌入异常信息，也必须将其脱敏。
        raw = redact(raw, key)
        if agent_dir is not None:
            append_jsonl(agent_dir / "events.jsonl", raw)
            event_type = raw.get("kind", type(event).__name__)
            print(f"  [OpenHands 事件] {event_type} {raw.get('tool_name', '')}".rstrip(), flush=True)
        if raw.get("code"):
            error_codes.append(raw["code"])
        if type(event).__name__ == "ActionEvent":
            result.tool_calls += 1
            calls_by_tool[raw.get("tool_name", "unknown")] += 1
        action = raw.get("action") or {}
        if raw.get("tool_name") == "finish" and isinstance(action.get("message"), str):
            result.final_response = action["message"]
        elif raw.get("source") == "agent" and raw.get("llm_message"):
            result.final_response = "".join(
                block.get("text", "") for block in raw["llm_message"].get("content", [])
                if block.get("type") == "text"
            )
        if tools_factory is not None:
            executor.on_event(event, conversation)
        if steps is not None:
            steps.observe(event)
            # 无工具回答和环境主动提交都按自然结束处理。
            if (isinstance(event, ObservationEvent) and steps.completed() >= max_main_steps
                    and conversation.state.execution_status == ConversationExecutionStatus.RUNNING
                    and not (tools_factory is not None and executor.terminal)):
                limit_reached = True
                conversation.state.execution_status = ConversationExecutionStatus.FINISHED

    if workspace is None:
        if agent_dir is not None:
            # 评估工作区必须与数据集及参考答案文件分离。
            workspace = agent_dir / "workspace"
            workspace.mkdir()
        else:
            workspace = Path.cwd()
    conversation_kwargs = {
        "agent": agent, "workspace": workspace, "callbacks": [on_event],
        "max_iteration_per_run": max_iterations,
    }
    if recorder is None:
        conversation_kwargs["visualizer"] = None
        conversation = Conversation(**conversation_kwargs)
    else:
        conversation = recorder.create_conversation(**conversation_kwargs)
    session_id = str(conversation.id)
    running = None
    try:
        if recorder is None:
            conversation.send_message(prompt)
            check_tools()
            running = asyncio.create_task(conversation.arun())
        else:
            # 记录器负责 send_message 及遥测、重试钩子；直接调用
            # arun() 会绕过其运行、轮次和模型尝试记录。
            running = asyncio.create_task(asyncio.to_thread(recorder.run, conversation, prompt))
        done, _ = await asyncio.wait([running], timeout=budget)
        if not done:
            # 在中断或清理可能失败前，先保存时间预算耗尽的异常。
            result.finish_reason = "timeout"
            raise TimeoutError(f"OpenHands 超过了 {budget} 秒的智能体时间预算")
        overflow = False
        try:
            await running
        except Exception as exc:
            if steps is None or agent.condenser is not None or not _context_overflow(exc):
                raise
            overflow = True
        if executor is not None and executor.failure is not None:
            if tools_factory is not None:
                raise executor.failure
            raise RuntimeError("任务容器命令通道失败") from executor.failure
        status = conversation.state.execution_status.value
        if overflow:
            result.finish_reason = "context_overflow"
        elif limit_reached and status == "finished":
            result.finish_reason = "max_main_steps"
        else:
            result.finish_reason = "max_iterations" if "MaxIterationsReached" in error_codes else status
        if result.finish_reason not in {"finished", "stuck", "max_iterations", "max_main_steps", "context_overflow"}:
            raise RuntimeError(f"OpenHands 已停止，状态：{status}: {error_codes}")
        if (tools_factory is not None and not executor.terminal
                and result.finish_reason in {"finished", "max_main_steps", "context_overflow"}):
            await executor.complete(result.final_response)
    except BaseException as exc:
        # 工具通道失败后，SDK 可能抛出异常或返回暂停状态。
        # 若其他 SDK 异常掩盖了工具错误，优先使用已保存的工具异常。
        tool_failure = executor.failure if executor is not None else None
        if (tool_failure is not None and exc is not tool_failure
                and (tools_factory is not None or exc.__cause__ is not tool_failure)):
            diagnostics.remember(tool_failure, "tool")
        diagnostics.remember(exc, "run")
    finally:
        if running is not None and not running.done():
            with diagnostics.stage("conversation.interrupt"):
                # SDK 的同步状态锁不能阻塞环境事件循环。
                await asyncio.to_thread(conversation.interrupt)
            with diagnostics.stage("run.join"):
                await running
        with diagnostics.stage("executor.drain"):
            if executor is not None:
                await executor.drain()
        with diagnostics.stage("token_context.final"):
            if token_meter is not None:
                token_meter.finish(conversation.state.view, conversation.agent.llm)
        with diagnostics.stage("metrics"):
            if steps is not None:
                result.main_steps = steps.completed()
                result.hit_main_step_limit = result.finish_reason == "max_main_steps"
                result.context_overflow = result.finish_reason == "context_overflow"
            metrics = llm.metrics
            tokens = metrics.accumulated_token_usage.model_dump(mode="json") if metrics.token_usages else None
            result.usage = {
                "tokens": tokens,  # 为已有调用方保留 SDK 的原始表示。
                "input_tokens": tokens.get("prompt_tokens") if tokens else None,
                "output_tokens": tokens.get("completion_tokens") if tokens else None,
                "total_tokens": tokens.get("total_tokens") if tokens else None,
                "cache_read_tokens": tokens.get("cache_read_tokens") if tokens else None,
                "cache_write_tokens": tokens.get("cache_write_tokens") if tokens else None,
                "reasoning_tokens": tokens.get("reasoning_tokens") if tokens else None,
                "cost_usd": metrics.accumulated_cost if metrics.costs else None,
                "tool_names": list(agent.tools_map),
                "tool_calls_by_name": dict(calls_by_tool),
            }
            if executor is not None:
                result.usage["shell_calls"] = executor.calls_by_tool["terminal"]
                result.usage["environment_calls"] = executor.calls
        with diagnostics.stage("conversation.close"):
            conversation.close()
    return diagnostics.finish(result, recorder=recorder, session_id=session_id)
