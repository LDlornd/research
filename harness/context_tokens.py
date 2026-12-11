"""使用参考 tokenizer 估算上下文，并按完成步数重算窗口增长。"""

import hashlib
import json
from importlib.metadata import version

from litellm import token_counter


_REFERENCE_MODEL = "gpt-4"
_REFERENCE_TOKENIZER = "cl100k_base"


def counter_metadata() -> dict:
    """记录计数口径；这些值不是目标模型的精确 token 数或 API usage。"""
    return {
        "counter": "litellm.token_counter",
        "litellm_version": version("litellm"),
        "tiktoken_version": version("tiktoken"),
        "reference_model": _REFERENCE_MODEL,
        "reference_tokenizer": _REFERENCE_TOKENIZER,
        "estimate": True,
        "chat_format": "LiteLLM gpt-4 reference chat wrapping and tool definitions",
        "image_counting": "default dimensions; no remote image fetch",
        "scope": "context estimate, not API usage or exact DeepSeek tokenization",
    }


def count_context(messages: list[dict], tools: list[dict]) -> int:
    """同时计入消息和实际工具 schema，计数失败时保留原始异常。"""
    tokens = token_counter(
        model=_REFERENCE_MODEL,
        messages=messages,
        tools=tools or None,
        use_default_image_token_count=True,
    )
    if (
        not isinstance(tokens, int)
        or isinstance(tokens, bool)
        or tokens < 0
        or (tokens == 0 and (messages or tools))
    ):
        raise ValueError(f"Invalid context token count: {tokens!r}")
    return tokens


def context_hash(messages: list[dict], tools: list[dict]) -> str:
    """固定字典键顺序和 JSON 编码，保留消息与工具的列表顺序。"""
    serialized = json.dumps(
        {"messages": messages, "tools": tools},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def window_growth(context_rows: list[dict], interval: int) -> list[dict]:
    """只使用 token/context 的 data，不把摘要请求计入主上下文增长。

    post[s] 是完成 s 步后的主请求或 terminal 快照；如果同一步有
    before_compression，则用它作为 pre[s]，否则 pre[s] = post[s]。
    窗口覆盖 (start_step, end_step]，压缩缩减量只计严格内部的边界。
    """
    if not isinstance(interval, int) or isinstance(interval, bool) or interval <= 0:
        raise ValueError("interval must be a positive integer")

    post: dict[int, int] = {}
    before: dict[int, int] = {}
    terminal_step: int | None = None
    for row in context_rows:
        kind = row.get("kind")
        if kind == "compression_input":
            continue
        if kind not in ("main_request", "before_compression", "terminal"):
            raise ValueError(f"Unknown context snapshot kind: {kind!r}")
        step = row.get("completed_steps")
        if not isinstance(step, int) or isinstance(step, bool) or step < 0:
            raise ValueError(f"Invalid completed_steps for {kind}: {step!r}")
        tokens = row.get("tokens")
        if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens < 0:
            raise ValueError(f"Invalid tokens at completed_steps={step}: {tokens!r}")
        if kind == "terminal":
            if terminal_step is not None:
                raise ValueError("Expected exactly one terminal context snapshot")
            terminal_step = step
        snapshots = before if kind == "before_compression" else post
        if step in snapshots:
            boundary = "before-compression" if kind == "before_compression" else "post-context"
            raise ValueError(f"Duplicate {boundary} snapshot at completed_steps={step}")
        snapshots[step] = tokens

    if terminal_step is None:
        raise ValueError("Missing terminal context snapshot")
    for snapshots in (post, before):
        for step in snapshots:
            if step > terminal_step:
                raise ValueError(f"Context snapshot at step {step} exceeds terminal step {terminal_step}")
    for step in range(terminal_step + 1):
        if step not in post:
            raise ValueError(f"Missing post-context snapshot at completed_steps={step}")

    windows = []
    for start in range(0, terminal_step, interval):
        end = min(start + interval, terminal_step)
        start_tokens = post[start]
        end_tokens = before.get(end, post[end])
        added_tokens = 0
        interior_reduction_tokens = 0
        for step in range(start + 1, end + 1):
            pre_tokens = before.get(step, post[step])
            added_tokens += pre_tokens - post[step - 1]
            if step < end:
                interior_reduction_tokens += pre_tokens - post[step]
        delta = end_tokens - start_tokens
        windows.append({
            "start_step": start,
            "end_step": end,
            "steps": end - start,
            "is_partial": end - start < interval,
            "start_tokens": start_tokens,
            "end_tokens": end_tokens,
            "context_delta_tokens": delta,
            "added_tokens": added_tokens,
            "interior_reduction_tokens": interior_reduction_tokens,
            "accounting_ok": added_tokens - interior_reduction_tokens == delta,
        })
    return windows
