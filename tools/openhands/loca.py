"""将当前 LOCA 环境的官方函数直接绑定到 OpenHands，不截断返回体。"""

import asyncio
from collections import Counter
from copy import deepcopy
from pathlib import Path
import threading
import time
from uuid import uuid4

from openhands.sdk import Action, ToolDefinition
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import ObservationEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.mcp.definition import MCPToolAction
from openhands.sdk.tool import Tool, ToolExecutor, register_tool
from openhands.sdk.utils import DEFAULT_TEXT_CONTENT_LIMIT
from pydantic import Field

from tools.openhands.observation import EnvironmentObservation
from utils.json_io import append_jsonl


class _FullToolMessage(Message):
    def _maybe_truncate_tool_text(self, text):
        return text


def _preserve_tool_text(llm):
    native_formatter = llm._to_chat_dicts

    def serialize(messages):
        # SDK 的同步/异步 Chat 路径在此汇合，传入的是已分离的消息副本。
        # 只为超限工具消息建立浅副本，不复制返回体或修改原始事件。
        for index, message in enumerate(messages):
            if message.role != "tool":
                continue
            length = sum(len(block.text) + 1 for block in message.content
                         if isinstance(block, TextContent)) - 1
            if length > DEFAULT_TEXT_CONTENT_LIMIT:
                messages[index] = _FullToolMessage.model_construct(
                    _fields_set=message.model_fields_set, **message.__dict__,
                )
        return native_formatter(messages)

    # 只绑定本次运行创建的原生 LLM 实例；不修改 SDK 类、常量或其他会话。
    # 保留 LLM 的原始类型，避免绕过 recorder 对基础 LLM 的发现和入账。
    object.__setattr__(llm, "_to_chat_dicts", serialize)


class LocaObservation(EnvironmentObservation):
    """保存官方返回文本及其归档关联，不添加 shell 结果包装。"""


class LocaExecutor:
    """在环境所属事件循环中执行 MCP 操作，由 runner 等待清理完成。"""

    def __init__(self, environment, loop, *, deadline, timeout, log_path: Path):
        self.environment = environment
        self.loop = loop
        self.deadline = deadline
        self.timeout = timeout
        self.log_path = Path(log_path)
        self.failure = None
        self.calls = 0
        self.calls_by_tool = Counter()
        self._closed = False
        self._pending = None
        self._tasks = set()
        self._guard = threading.Lock()
        self._idle = threading.Event()
        self._idle.set()

    @property
    def terminal(self):
        return self.environment.terminal

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("智能体时间预算已耗尽")
        return min(self.timeout, remaining)

    async def _call(self, name, arguments):
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            timeout = self._remaining()
            self.calls += 1
            index = self.calls
            self.calls_by_tool[name] += 1
            append_jsonl(self.log_path, {
                "type": "call", "index": index, "tool_name": name, "arguments": arguments,
            })
            result = await self.environment.call_tool(name, arguments, timeout=timeout)
            text = result["text"]
            if not isinstance(text, str) or type(result["is_error"]) is not bool:
                raise TypeError("LOCA 工具必须返回原始文本和布尔 is_error")
            append_jsonl(self.log_path, {
                "type": "result", "index": index, "tool_name": name,
                "text": text, "is_error": result["is_error"], "terminal": result["terminal"],
            })
            return LocaObservation.from_text(
                text, is_error=result["is_error"], environment_call_index=index,
            )
        except BaseException as exc:
            self.failure = exc
            raise
        finally:
            self._tasks.discard(task)

    def call(self, name, arguments, conversation):
        with self._guard:
            if self._closed:
                raise RuntimeError("LOCA 工具通道已关闭")
            self._idle.clear()
            future = asyncio.run_coroutine_threadsafe(self._call(name, arguments), self.loop)
            self._pending = future
        try:
            observation = future.result()
            if self.terminal and conversation is not None and conversation.cancel_token is not None:
                # 同一响应中排在 claim_done 后面的动作不得再改变终态。
                conversation.cancel_token.cancel()
            return observation
        except Exception:
            if conversation is not None and conversation.cancel_token is not None:
                conversation.cancel_token.cancel()
            raise
        finally:
            with self._guard:
                self._pending = None
                self._idle.set()

    def on_event(self, event, conversation):
        # SDK 先执行动作批次再发出观测；在观测落盘后提交结束状态，
        # 让原生循环停止，而不是为 claim_done 再请求一次模型。
        if self.failure is not None:
            conversation.pause()
        elif isinstance(event, ObservationEvent) and self.terminal:
            conversation.state.execution_status = ConversationExecutionStatus.FINISHED

    async def complete(self, text):
        try:
            await self.environment.complete(text, timeout=self._remaining())
        except BaseException as exc:
            self.failure = exc
            raise

    async def drain(self):
        with self._guard:
            self._closed = True
            if self._pending is not None:
                self._pending.cancel()
        await asyncio.sleep(0)
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
        await asyncio.to_thread(self._idle.wait)


class LocaToolExecutor(ToolExecutor):
    def __init__(self, bridge, name):
        self.bridge = bridge
        self.name = name

    def __call__(self, action, conversation=None):
        return self.bridge.call(self.name, action.data, conversation)


class LocaTool(ToolDefinition[MCPToolAction, LocaObservation]):
    function: dict = Field(description="官方 OpenAI function 定义")

    @property
    def name(self):
        return self.function["name"]

    def _get_tool_schema(self, add_security_risk_prediction=False, action_type=None):
        # 不经过 Pydantic schema 往返，也不注入 summary/security_risk。
        return deepcopy(self.function["parameters"])

    def action_from_arguments(self, arguments: dict) -> Action:
        return MCPToolAction(data=arguments)

    @classmethod
    def create(cls, conv_state=None, *, function, bridge, **params):
        return [cls(
            function=function, description=function.get("description", ""),
            action_type=MCPToolAction, observation_type=LocaObservation,
            executor=LocaToolExecutor(bridge, function["name"]),
        )]


def create_tools(*, environment, loop, deadline, timeout, log_path, llm):
    """返回原生 Tool 列表、实际名称集合和 runner 持有的执行通道。"""
    _preserve_tool_text(llm)
    bridge = LocaExecutor(environment, loop, deadline=deadline, timeout=timeout, log_path=log_path)
    specs, names = [], set()
    for schema in environment.tool_schemas:
        if schema.get("type") != "function" or not isinstance(schema.get("function"), dict):
            raise ValueError("LOCA 工具必须提供 OpenAI function schema")
        function = schema["function"]
        name = function.get("name")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError(f"LOCA 工具名称为空或重复：{name!r}")
        if not isinstance(function.get("parameters"), dict):
            raise ValueError(f"LOCA 工具缺少参数 schema：{name}")
        definition, = LocaTool.create(function=function, bridge=bridge)
        binding = "loca_" + uuid4().hex
        register_tool(binding, definition)
        specs.append(Tool(name=binding))
        names.add(name)
    if not specs:
        raise ValueError("LOCA 环境没有可用工具")
    return specs, names, bridge
