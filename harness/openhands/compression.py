"""按主模型响应计步，通过 SDK Condensation 提交共享模块生成的摘要。"""

from typing import Any
from openhands.sdk.context.condenser.base import CondenserBase
from openhands.sdk.context.view import View
from openhands.sdk.event import ActionEvent, Condensation, MessageEvent, ObservationEvent
from openhands.sdk.event.base import Event, LLMConvertibleEvent
from openhands.sdk.event.condenser import CondensationSummaryEvent
from openhands.sdk.event.llm_convertible.observation import ObservationBaseEvent
from openhands.sdk.llm import LLM, LLMResponse, Message, TextContent
from pydantic import Field, PrivateAttr

from compression.summarize import CompressionResult, asummarize_history, summarize_history
from tools.openhands.observation import EnvironmentObservation
from tools.output_archive import OutputArchive, OutputAssociationError


def history_messages(view: View, output_archive: OutputArchive | None = None) -> list[dict]:
    """仅在压缩输入中恢复截断观测，不修改 SDK 事件或主模型观测。"""
    events = view.events
    for index, event in enumerate(view.events):
        if (isinstance(event, ObservationEvent)
                and isinstance(event.observation, EnvironmentObservation)
                and event.observation.truncated_fields):
            if output_archive is None:
                raise OutputAssociationError(f"截断观测未绑定完整输出档案：{event.tool_call_id}")
            full_text = output_archive.read(event.tool_call_id, event.observation.environment_call_index)
            observation = event.observation.model_copy(update={"content": [TextContent(text=full_text)]})
            if events is view.events:
                events = list(view.events)
            events[index] = event.model_copy(update={"observation": observation})
    return [message.model_dump(mode="json", exclude_none=True)
            for message in LLMConvertibleEvent.events_to_messages(events)]


def _messages(messages: list[dict[str, str]]) -> list[Message]:
    return [Message(role=message["role"], content=[TextContent(text=message["content"])])
            for message in messages]


def _result(response: LLMResponse) -> CompressionResult:
    raw = response.raw_response
    if (getattr(raw, "status", None) in {"incomplete", "failed", "cancelled"}
            or any(choice.finish_reason in {"length", "content_filter"}
                   for choice in getattr(raw, "choices", []))):
        raise ValueError("压缩模型未完整生成摘要，未提交压缩")
    usage = raw.usage
    return CompressionResult(
        summary="\n".join(block.text for block in response.message.content if isinstance(block, TextContent)),
        usage=usage.model_dump(mode="json") if usage is not None else None,
        request_id=response.id,
    )


class MainStepCounter:
    """同一主响应的所有工具结果到齐后计一步，无工具响应也计一步。"""

    def __init__(self):
        self._pending: dict[str, set[str]] = {}
        self._calls: dict[str, str] = {}
        self._completed = 0

    def observe(self, event: Event) -> None:
        if isinstance(event, ActionEvent):
            self._pending.setdefault(event.llm_response_id, set()).add(event.tool_call_id)
            self._calls[event.tool_call_id] = event.llm_response_id
        elif isinstance(event, ObservationBaseEvent):
            response_id = self._calls.pop(event.tool_call_id, None)
            if response_id is not None:
                self._pending[response_id].discard(event.tool_call_id)
        elif isinstance(event, MessageEvent) and event.source == "agent" and event.llm_response_id:
            self._pending.setdefault(event.llm_response_id, set())

    def completed(self) -> int:
        completed = [response_id for response_id, calls in self._pending.items() if not calls]
        for response_id in completed:
            del self._pending[response_id]
        self._completed += len(completed)
        return self._completed


class FixedIntervalCondenser(CondenserBase):
    """runner 将原生事件交给 observe；摘要 LLM 作为字段供 recorder 枚举。"""

    llm: LLM
    task: str
    interval: int = Field(gt=0, strict=True)
    _steps: MainStepCounter = PrivateAttr(default_factory=MainStepCounter)
    _last: int = PrivateAttr(default=0)
    _output_archive: OutputArchive | None = PrivateAttr(default=None)
    _token_recorder: Any = PrivateAttr(default=None)

    def bind_token_recorder(self, recorder) -> None:
        self._token_recorder = recorder

    def bind_output_archive(self, archive: OutputArchive) -> None:
        self._output_archive = archive

    def observe(self, event: Event) -> None:
        self._steps.observe(event)

    def _due(self) -> bool:
        return self._steps.completed() - self._last >= self.interval

    def _generate(self, messages: list[dict[str, str]]) -> CompressionResult:
        sdk_messages = _messages(messages)
        measurement = self._token_recorder.compression_input(sdk_messages, self.llm) if self._token_recorder else None
        result = _result(self.llm.generate(messages=sdk_messages, store=False))
        if measurement is not None:
            self._token_recorder.link_response(measurement, result.request_id, "compression")
        return result

    async def _agenerate(self, messages: list[dict[str, str]]) -> CompressionResult:
        sdk_messages = _messages(messages)
        measurement = self._token_recorder.compression_input(sdk_messages, self.llm) if self._token_recorder else None
        result = _result(await self.llm.agenerate(messages=sdk_messages, store=False))
        if measurement is not None:
            self._token_recorder.link_response(measurement, result.request_id, "compression")
        return result

    def _condensation(self, view: View, result: CompressionResult) -> Condensation:
        forgotten = {event.id for event in view.events if (
            isinstance(event, (ActionEvent, ObservationBaseEvent, CondensationSummaryEvent))
            or isinstance(event, MessageEvent) and event.source == "agent"
        )}
        condensation = Condensation(
            forgotten_event_ids=forgotten,
            summary="【历史摘要】\n" + result.summary,
            summary_offset=len(view.events) - len(forgotten),
            llm_response_id=result.request_id,
        )
        self._last = self._steps.completed()
        return condensation

    def condense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:
        if not self._due():
            return view
        result = summarize_history(
            history_messages(view, self._output_archive), task=self.task, generate=self._generate,
        )
        return self._condensation(view, result)

    async def acondense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:
        if not self._due():
            return view
        result = await asummarize_history(
            history_messages(view, self._output_archive), task=self.task, generate=self._agenerate,
        )
        return self._condensation(view, result)
