"""加载固定的 LOCA 128K 资源包并复用官方 sandbox 服务。"""

import hashlib
import json
import math
from pathlib import Path

from datasets.package import read_package_index, resource_path
from evaluation.contracts import AgentResult, PreparedTask, Score, Task, TrialContext
from utils.json_io import write_json


TASK_FORMAT = "research-loca-v1"
_COMMIT = "2b4a1c77bd65d83750372ee079a2e5c5d13cb27c"
_ARCHIVE_SHA256 = "092565086b8b5b1737c8746e2f6be9f133d3d374a32290ef0a754ddaa4db81dd"
_CONFIG_MANIFEST = "upstream/inference/react/final_128k_set_config_multi_seed.json"


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _object(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise ValueError(f"LOCA resource requires an object with schema_version=1: {path}")
    return value


def _configuration_sha256(configuration: dict) -> str:
    raw = json.dumps(configuration, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _package(index: Path):
    package = read_package_index(index, task_format=TASK_FORMAT)
    provenance = package.metadata["provenance"]
    if provenance["commit"] != _COMMIT or provenance["archive_sha256"] != _ARCHIVE_SHA256:
        raise ValueError("LOCA package must use the approved upstream revision and archive")
    manifest_path = resource_path(package.root, provenance["source_manifest"])
    if _sha256(manifest_path) != provenance["source_manifest_sha256"]:
        raise ValueError("LOCA source manifest checksum does not match dataset.json")
    manifest = _object(manifest_path)
    if (manifest["upstream"]["commit"] != _COMMIT
            or manifest["upstream"]["archive_sha256"] != _ARCHIVE_SHA256
            or manifest["configuration_manifest"] != provenance["configuration_manifest"]
            or manifest["configuration_manifest"]["path"] != _CONFIG_MANIFEST):
        raise ValueError("LOCA source provenance does not match the approved 128K manifest")
    config_path = resource_path(package.root, _CONFIG_MANIFEST)
    if _sha256(config_path) != manifest["configuration_manifest"]["sha256"]:
        raise ValueError("LOCA official configuration manifest checksum mismatch")
    configurations = json.loads(config_path.read_text(encoding="utf-8"))["configurations"]
    expected_ids = []
    groups: dict[str, set[int]] = {}
    for configuration in configurations:
        name = configuration["env_class"].rsplit(".", 1)[1]
        seed = configuration["env_params"]["seed"]
        if not isinstance(configuration["name"], str) or type(seed) is not int:
            raise ValueError("Invalid official LOCA configuration identity")
        expected_ids.append(f"{name}-seed{seed}")
        groups.setdefault(name, set()).add(seed)
    if (len(expected_ids) != 75 or len(set(expected_ids)) != 75 or len(groups) != 15
            or any(len(seeds) != 5 for seeds in groups.values())
            or [row["id"] for row in package.index["tasks"]] != expected_ids):
        raise ValueError("LOCA index must preserve the official 15 × 5 manifest and its order")
    return package, manifest, configurations


def _task_document(package, manifest: dict, configurations: list[dict], row: dict) -> dict:
    path = resource_path(package.root, row["task_file"])
    if _sha256(path) != row["task_sha256"]:
        raise ValueError(f"LOCA task checksum mismatch: {row['id']}")
    document = _object(path)
    source = document["source"]
    position = source["configuration_index"]
    if type(position) is not int or not 0 <= position < len(configurations):
        raise ValueError(f"Invalid LOCA configuration position: {row['id']}")
    configuration = configurations[position]
    if (document["id"] != row["id"]
            or f"{configuration['env_class'].rsplit('.', 1)[1]}-seed{configuration['env_params']['seed']}" != row["id"]
            or document["configuration"] != configuration
            or source != manifest["task_sources"][row["id"]]
            or source["configuration_manifest"] != _CONFIG_MANIFEST
            or source["configuration_sha256"] != _configuration_sha256(configuration)
            or row["env_class"] != configuration["env_class"]
            or row["seed"] != configuration["env_params"]["seed"]):
        raise ValueError(f"LOCA task differs from its official configuration: {row['id']}")
    if not isinstance(document["instruction"], str) or not document["instruction"].strip():
        raise ValueError(f"Empty LOCA instruction: {row['id']}")
    return document


def load_tasks(index: Path, task_ids: list[str] | None = None) -> list[Task]:
    """Keep the official order, or exactly the explicitly requested ID order."""
    package, manifest, configurations = _package(index)
    by_id = {row["id"]: row for row in package.index["tasks"]}
    selected = list(by_id) if task_ids is None else task_ids
    if (not selected or any(not isinstance(task_id, str) for task_id in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError("LOCA task selection must contain unique nonempty task IDs")
    unknown = set(selected) - by_id.keys()
    if unknown:
        raise ValueError(f"Unknown LOCA task IDs: {sorted(unknown)}")
    tasks = []
    for task_id in selected:
        row = by_id[task_id]
        document = _task_document(package, manifest, configurations, row)
        tasks.append(Task(
            id=task_id,
            instruction=document["instruction"],
            metadata={"env_class": row["env_class"], "seed": row["seed"],
                      "information_scale": "128K"},
            agent_timeout_sec=3600,
            source={"index": str(package.index_path), "row": row,
                    "index_sha256": package.index_sha256,
                    "dataset_sha256": package.dataset_sha256,
                    "source_manifest_sha256": package.metadata["provenance"]["source_manifest_sha256"],
                    "task_sha256": row["task_sha256"]},
        ))
    return tasks


def _verify_sources(package, manifest: dict) -> None:
    files = manifest["files"]
    paths = [row["path"] for row in files]
    if len(set(paths)) != len(paths) or paths != sorted(paths):
        raise ValueError("LOCA source manifest must have unique sorted resource paths")
    for row in files:
        if not row["path"].startswith("upstream/"):
            raise ValueError("LOCA source manifest contains a non-upstream resource")
        path = resource_path(package.root, row["path"])
        if not path.is_file() or _sha256(path) != row["sha256"]:
            raise ValueError(f"LOCA upstream resource checksum mismatch: {row['path']}")
    upstream = resource_path(package.root, "upstream")
    actual = set()
    for path in upstream.rglob("*"):
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"LOCA source resources cannot be links: {path}")
        if path.is_file():
            actual.add(path.relative_to(package.root).as_posix())
    if actual != set(paths):
        raise ValueError("LOCA upstream resources were added or removed after packaging")


def prepare_task(task: Task, destination: Path, condition: str) -> PreparedTask:
    """Recheck immutable resources and write only this trial's runtime inputs."""
    if condition != "baseline":
        raise ValueError(f"Unsupported LOCA condition: {condition}")
    package, manifest, configurations = _package(Path(task.source["index"]))
    if (package.index_sha256 != task.source["index_sha256"]
            or package.dataset_sha256 != task.source["dataset_sha256"]
            or package.metadata["provenance"]["source_manifest_sha256"] != task.source["source_manifest_sha256"]):
        raise ValueError("LOCA package changed after experiment planning")
    rows = {row["id"]: row for row in package.index["tasks"]}
    row = rows[task.id]
    if row != task.source["row"] or row["task_sha256"] != task.source["task_sha256"]:
        raise ValueError(f"LOCA task index changed after planning: {task.id}")
    document = _task_document(package, manifest, configurations, row)
    if task.instruction != document["instruction"]:
        raise ValueError(f"LOCA planned instruction changed: {task.id}")
    _verify_sources(package, manifest)
    destination = Path(destination).resolve()
    if destination.is_relative_to(package.root):
        raise ValueError("LOCA trial preparation cannot mutate the source package")
    destination.mkdir(parents=True, exist_ok=False)
    destination.chmod(0o700)
    runtime_input = destination / "loca-task.json"
    write_json(runtime_input, {
        "id": task.id, "instruction": task.instruction,
        "configuration": document["configuration"], "package_root": str(package.root),
        "source_manifest_sha256": package.metadata["provenance"]["source_manifest_sha256"],
    })
    runtime_input.chmod(0o600)
    (destination / "task.md").write_text(
        "---\nname: " + task.id + "\nagent:\n  timeout_sec: 3600\n---\n" + task.instruction,
        encoding="utf-8",
    )
    return PreparedTask(task_dir=destination)


def create_environment(task_dir: Path, *, output_dir: Path, **options):
    from environment.loca import LocaEnvironment

    return LocaEnvironment(task_dir, output_dir=output_dir, **options)


async def setup_environment(context: TrialContext) -> None:
    if context.condition != "baseline" or context.prepared.skills_dir is not None or context.prepared.skill_catalog:
        raise ValueError("LOCA baseline cannot expose injected skills")
    environment = context.environment
    await environment.setup()
    if environment.instruction != context.task.instruction:
        raise ValueError("LOCA runtime instruction differs from the packaged official instruction")
    if environment.terminal is not False:
        raise RuntimeError("LOCA runtime must not score before the agent begins")
    schemas = environment.tool_schemas
    if not isinstance(schemas, list) or not schemas:
        raise ValueError("LOCA runtime did not expose official tool schemas")
    names = set()
    for schema in schemas:
        function = schema.get("function", {}) if isinstance(schema, dict) else {}
        name = function.get("name")
        if (schema.get("type") != "function" or not isinstance(name, str) or not name
                or name in names or not isinstance(function.get("parameters"), dict)):
            raise ValueError("LOCA runtime exposed an invalid or duplicate function schema")
        names.add(name)


_MIN_MAIN_STEPS = 30


def _diagnostics(context: TrialContext, agent: AgentResult) -> dict:
    """Read existing event and usage outputs; never tokenize or charge a model again."""
    events_path = context.output_dir / "agent" / "events.jsonl"
    if not events_path.is_file():
        return {"completed_main_steps": None, "long_horizon_eligible": None,
                "eligibility_min_steps": _MIN_MAIN_STEPS, "events_available": False,
                "context_tokens": None, "agent_usage": agent.usage}
    pending: dict[str, set[str]] = {}
    calls: dict[str, str] = {}
    snapshots = []
    counter = None
    with events_path.open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            response_id = event.get("llm_response_id")
            call_id = event.get("tool_call_id")
            if event.get("source") == "agent" and response_id:
                if "action" in event and call_id:
                    pending.setdefault(response_id, set()).add(call_id)
                    calls[call_id] = response_id
                elif event.get("llm_message") is not None:
                    pending.setdefault(response_id, set())
            if call_id and "observation" in event:
                response = calls.pop(call_id, None)
                if response is not None:
                    pending[response].discard(call_id)
            data = event.get("data", {})
            if event.get("type") == "token/context" and data.get("kind") != "compression_input":
                snapshots.append({key: data.get(key) for key in ("kind", "completed_steps", "tokens")})
            elif event.get("type") == "token/counter":
                counter = data.get("counter")
    steps = agent.main_steps
    if steps is None:
        steps = sum(not call_ids for call_ids in pending.values())
    context_tokens = None
    if snapshots:
        terminal = next((row["tokens"] for row in reversed(snapshots) if row["kind"] == "terminal"), None)
        context_tokens = {"initial": snapshots[0]["tokens"], "terminal": terminal,
                          "peak": max(row["tokens"] for row in snapshots), "counter": counter}
    return {"completed_main_steps": steps, "long_horizon_eligible": steps >= _MIN_MAIN_STEPS,
            "eligibility_min_steps": _MIN_MAIN_STEPS, "events_available": True,
            "context_tokens": context_tokens, "agent_usage": agent.usage}


async def evaluate(context: TrialContext, agent: AgentResult) -> Score:
    """Read official terminal evidence independently of the experiment stop reason."""
    if agent.finish_reason == "timeout":
        raise TimeoutError("LOCA agent exceeded its time budget before evaluation")
    cutoff = agent.finish_reason in {"max_main_steps", "context_overflow"}
    if cutoff and not context.environment.terminal:
        raise RuntimeError(f"LOCA missing terminal evaluation after {agent.finish_reason}")
    if not cutoff and agent.finish_reason not in {"finished", "stuck", "max_iterations"}:
        raise RuntimeError(f"LOCA infrastructure or agent failure: {agent.finish_reason}")
    diagnostics = _diagnostics(context, agent)
    if agent.finish_reason in {"max_iterations", "stuck"} or not context.environment.terminal:
        reason = agent.finish_reason if agent.finish_reason != "finished" else "unsubmitted"
        evidence = {"reward": 0.0, "metrics": {"official_scoring_invoked": False,
                                               "termination_reason": reason}}
    else:
        evidence = await context.environment.score()
        reward = evidence["reward"]
        if (isinstance(reward, bool) or not isinstance(reward, (int, float))
                or not math.isfinite(reward) or reward not in (0, 1)
                or not isinstance(evidence.get("metrics"), dict)):
            raise ValueError("LOCA official scorer must return a terminal 0/1 reward and metrics")
    write_json(context.output_dir / "verifier" / "loca-evaluation.json", evidence)
    metrics = {**evidence["metrics"], **diagnostics,
               "termination_reason": evidence["metrics"].get("termination_reason", "official_terminal"),
               "official_scoring_invoked": context.environment.terminal and (cutoff or agent.finish_reason == "finished"),
               "official_evidence": "verifier/loca-evaluation.json"}
    if cutoff:
        metrics["termination_reason"] = agent.finish_reason
    metrics["official_reward"] = evidence["reward"] if metrics["official_scoring_invoked"] else None
    metrics["main_success"] = agent.finish_reason != "context_overflow" and evidence["reward"] == 1
    return Score(reward=float(evidence["reward"]), metrics=metrics)
