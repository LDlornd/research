"""在原生 condenser 接口记录文本 chat 上下文，不改变请求与触发规则。"""

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from openhands.sdk.context.condenser.base import CondenserBase
from openhands.sdk.context.view import View
from openhands.sdk.event import ActionEvent, Condensation, MessageEvent
from openhands.sdk.event.base import Event, LLMConvertibleEvent
from openhands.sdk.llm import LLM, Message, TextContent
from openhands.sdk.tool import ToolDefinition
from pydantic import PrivateAttr

from harness.context_tokens import context_hash, count_context, counter_metadata
from harness.openhands.compression import FixedIntervalCondenser, MainStepCounter
from utils.json_io import append_jsonl


class TokenContextCondenser(CondenserBase):
    """只包装当前固定步 condenser 或无压缩路径；记录资源由 runner 提供。"""

    delegate: FixedIntervalCondenser | None = None
    _steps: MainStepCounter = PrivateAttr(default_factory=MainStepCounter)
    _path: Path = PrivateAttr()
    _model: str = PrivateAttr()
    _sanitize: Any = PrivateAttr()
    _tools: list[dict] | None = PrivateAttr(default=None)
    _serial: int = PrivateAttr(default=0)
    _awaiting: int | None = PrivateAttr(default=None)
    _after_compression: str | None = PrivateAttr(default=None)

    def configure(self, path: Path, model: str, sanitize: Callable) -> None:
        self._path, self._model, self._sanitize = path, model, sanitize

    def _write(self, kind: str, data: dict) -> None:
        append_jsonl(self._path, self._sanitize({"type": kind, "data": data}))

    def bind_tools(self, tools: Iterable[ToolDefinition]) -> None:
        if self._tools is not None:
            return
        self._tools = [tool.to_openai_tool(add_security_risk_prediction=True) for tool in tools]
        self._write("token/counter", {
            "counter": counter_metadata(), "model": self._model, "tools": self._tools,
            "scope": "native chat 文本；包含 system、消息包装和实际工具 schema；参考 tokenizer 估算，非 API 实际用量",
        })

    def observe(self, event: Event) -> None:
        self._steps.observe(event)
        if (isinstance(event, (ActionEvent, MessageEvent)) and event.source == "agent"
                and event.llm_response_id and self._awaiting is not None):
            self.link_response(self._awaiting, event.llm_response_id, "agent")
            self._awaiting = None

    def _snapshot(self, messages: list[Message], llm: LLM, tools: list[dict]) -> dict:
        if llm.uses_responses_api() or (tools and not llm.native_tool_calling):
            raise ValueError("record_context_tokens 当前只支持原生工具调用的 chat API")
        if any(not isinstance(block, TextContent) for message in messages for block in message.content):
            raise ValueError("record_context_tokens 当前只支持文本上下文，不估算图片 token")
        formatted = llm.format_messages_for_llm(messages)
        self._serial += 1
        return {
            "measurement_id": self._serial, "completed_steps": self._steps.completed(),
            "model": llm.model, "tokens": count_context(formatted, tools),
            "context_hash": context_hash(formatted, tools), "messages": formatted, "tools": tools,
            "compression_id": None, "after_compression_id": None,
        }

    def _main_snapshot(self, view: View, llm: LLM | None) -> dict:
        if llm is None or self._tools is None:
            raise RuntimeError("token 记录器尚未绑定主模型或工具 schema")
        return self._snapshot(LLMConvertibleEvent.events_to_messages(view.events), llm, self._tools)

    def _save(self, snapshot: dict, kind: str, *, retain_payload: bool = False) -> int:
        snapshot["kind"] = kind
        if not retain_payload:
            del snapshot["messages"], snapshot["tools"]
        self._write("token/context", snapshot)
        return snapshot["measurement_id"]

    def compression_input(self, messages: list[Message], llm: LLM) -> int:
        return self._save(self._snapshot(messages, llm, []), "compression_input")

    def link_response(self, measurement_id: int, response_id: str, purpose: str) -> None:
        self._write("token/response", {
            "measurement_id": measurement_id, "response_id": response_id, "purpose": purpose,
        })

    def _prepared(self, snapshot: dict, result: View | Condensation) -> View | Condensation:
        if isinstance(result, Condensation):
            snapshot["compression_id"] = result.id
            self._save(snapshot, "before_compression", retain_payload=True)
            self._after_compression = result.id
        else:
            snapshot["after_compression_id"] = self._after_compression
            self._awaiting = self._save(snapshot, "main_request")
            self._after_compression = None
        return result

    def condense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:
        snapshot = self._main_snapshot(view, agent_llm)
        result = self.delegate.condense(view, agent_llm=agent_llm) if self.delegate is not None else view
        return self._prepared(snapshot, result)

    async def acondense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:
        snapshot = self._main_snapshot(view, agent_llm)
        result = await self.delegate.acondense(view, agent_llm=agent_llm) if self.delegate is not None else view
        return self._prepared(snapshot, result)

    def finish(self, view: View, llm: LLM) -> None:
        self._save(self._main_snapshot(view, llm), "terminal", retain_payload=True)
