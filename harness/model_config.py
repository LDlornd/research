"""Validate and select the model settings shared by both harnesses."""


def require_sampling(model: dict, token_field: str) -> dict:
    for field in (token_field, "reasoning_effort"):
        if field not in model:
            raise ValueError(f"[model] 缺少必填项 {field}")
    tokens = model[token_field]
    if type(tokens) is not int or tokens <= 0:
        raise ValueError(f"[model] {token_field} 必须为正整数")
    effort = model["reasoning_effort"]
    if not isinstance(effort, str) or not effort.strip():
        raise ValueError("[model] reasoning_effort 必须为非空字符串")
    return {token_field: tokens, "reasoning_effort": effort}
