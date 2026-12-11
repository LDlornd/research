"""在追加式工具日志中关联 SDK 调用与完整结果，按字节位置读取原文。"""

import json
from pathlib import Path

from utils.json_io import append_jsonl


class OutputAssociationError(ValueError):
    """调用关联缺失、冲突或与观测中的 index 不一致。"""


class OutputArchive:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._offset = 0
        self._results: dict[int, int] = {}
        self._links: dict[str, tuple[int, str]] = {}

    def link(self, tool_call_id: str, index: int, tool_name: str) -> None:
        append_jsonl(self.path, {"type": "link", "tool_call_id": tool_call_id,
                                 "index": index, "tool_name": tool_name})

    def read(self, tool_call_id: str, expected_index: int | None) -> str:
        """返回截断前的结果 JSON；只有调用 ID 和 index 同时匹配才返回。"""
        result = None
        with self.path.open("rb") as stream:
            stream.seek(self._offset)
            while True:
                position = stream.tell()
                line = stream.readline()
                if not line:
                    break
                row = json.loads(line)
                if row["type"] == "result" and row["index"] is not None:
                    index = row["index"]
                    if index in self._results:
                        raise OutputAssociationError(f"完整工具结果的 index 重复：{index}")
                    self._results[index] = position
                    if index == expected_index:
                        result = row
                elif row["type"] == "link":
                    call_id = row["tool_call_id"]
                    link = (row["index"], row["tool_name"])
                    if call_id in self._links and self._links[call_id] != link:
                        raise OutputAssociationError(f"工具调用存在冲突关联：{call_id}")
                    self._links[call_id] = link
                self._offset = stream.tell()
            link = self._links.get(tool_call_id)
            if link is None or link[0] != expected_index:
                raise OutputAssociationError(
                    f"工具调用关联缺失或 index 不匹配：{tool_call_id}, expected_index={expected_index}"
                )
            position = self._results.get(link[0])
            if position is None:
                raise OutputAssociationError(f"找不到完整工具结果：index={expected_index}")
            if result is None:
                stream.seek(position)
                result = json.loads(stream.readline())
        if result["tool_name"] != link[1]:
            raise OutputAssociationError(f"工具名称与关联不匹配：{tool_call_id}")
        return json.dumps({key: value for key, value in result.items()
                           if key not in {"type", "index", "tool_name"}}, ensure_ascii=False)
