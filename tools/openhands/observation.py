from openhands.sdk import Observation


class EnvironmentObservation(Observation):
    """环境结果的归档索引与截断字段；这些元数据不进入模型可见正文。"""

    environment_call_index: int | None = None
    truncated_fields: tuple[str, ...] = ()


class RegistryObservation(EnvironmentObservation):
    pass

