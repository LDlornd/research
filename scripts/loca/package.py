"""从固定的官方 loca-sandbox 源码生成 128K 资源包，不导入上游模块。"""

import argparse
import ast
import hashlib
import json
from pathlib import Path


COMMIT = "2b4a1c77bd65d83750372ee079a2e5c5d13cb27c"
ARCHIVE_SHA256 = "092565086b8b5b1737c8746e2f6be9f133d3d374a32290ef0a754ddaa4db81dd"
MANIFEST = "upstream/inference/react/final_128k_set_config_multi_seed.json"
REPOSITORY = "https://github.com/hkust-nlp/LOCA-bench"


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def configuration_sha256(configuration: dict) -> str:
    raw = json.dumps(configuration, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def environment_source(root: Path, class_path: str) -> Path:
    module, name = class_path.rsplit(".", 1)
    path = root / "upstream" / (module.replace(".", "/") + ".py")
    if path.is_file():
        return path
    package_path = root / "upstream" / module.replace(".", "/")
    initializer = package_path / "__init__.py"
    tree = ast.parse(initializer.read_text(encoding="utf-8"), filename=str(initializer))
    for node in tree.body:
        if (isinstance(node, ast.ImportFrom) and node.level == 1 and node.module
                and any((alias.asname or alias.name) == name for alias in node.names)):
            return package_path / (node.module.replace(".", "/") + ".py")
    raise ValueError(f"No static environment source for {class_path}")


def instruction(path: Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "TASK_INSTRUCTION"
                        for target in node.targets)):
            value = ast.literal_eval(node.value)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"TASK_INSTRUCTION must be a nonempty string: {path}")
            return value
    raise ValueError(f"No literal TASK_INSTRUCTION: {path}")


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")


def package(root: Path) -> None:
    root = root.resolve(strict=True)
    configurations = json.loads((root / MANIFEST).read_text(encoding="utf-8"))["configurations"]
    groups: dict[str, list[int]] = {}
    tasks = []
    task_sources = {}
    for position, configuration in enumerate(configurations):
        name = configuration["env_class"].rsplit(".", 1)[1]
        seed = configuration["env_params"]["seed"]
        if not isinstance(configuration["name"], str) or type(seed) is not int:
            raise ValueError(f"Invalid official configuration at position {position}")
        groups.setdefault(name, []).append(seed)
        task_id = f"{name}-seed{seed}"
        environment_file = environment_source(root, configuration["env_class"]).relative_to(root).as_posix()
        source = {
            "configuration_manifest": MANIFEST,
            "configuration_index": position,
            "configuration_sha256": configuration_sha256(configuration),
            "environment_file": environment_file,
            "environment_sha256": sha256(root / environment_file),
        }
        document = {
            "schema_version": 1,
            "id": task_id,
            "instruction": instruction(root / environment_file),
            "configuration": configuration,
            "source": source,
        }
        task_file = f"tasks/{task_id}.json"
        write_json(root / task_file, document)
        tasks.append({"id": task_id, "task_file": task_file,
                      "task_sha256": sha256(root / task_file),
                      "env_class": configuration["env_class"], "seed": seed})
        task_sources[task_id] = source
    if len(tasks) != 75 or len(groups) != 15 or any(len(seeds) != 5 or len(set(seeds)) != 5
                                                  for seeds in groups.values()):
        raise ValueError("Official 128K manifest must contain 15 environments × 5 seeds")
    if len({row["id"] for row in tasks}) != len(tasks):
        raise ValueError("Official task IDs are not unique")
    files = []
    for path in sorted((root / "upstream").rglob("*"), key=lambda path: path.as_posix()):
        if path.is_symlink():
            raise ValueError(f"Upstream source cannot contain links: {path}")
        if path.is_file():
            files.append({"path": path.relative_to(root).as_posix(), "sha256": sha256(path)})
    source_manifest = {
        "schema_version": 1,
        "upstream": {"repository": REPOSITORY, "commit": COMMIT,
                     "archive_sha256": ARCHIVE_SHA256},
        "configuration_manifest": {"path": MANIFEST, "sha256": sha256(root / MANIFEST)},
        "files": files,
        "task_sources": task_sources,
    }
    write_json(root / "source-manifest.json", source_manifest)
    write_json(root / "index.json", {"schema_version": 1, "task_count": 75, "tasks": tasks})
    write_json(root / "dataset.json", {
        "schema_version": 1, "id": "loca", "version": COMMIT,
        "task_format": "research-loca-v1",
        "information_scale": "128K",
        "provenance": {**source_manifest["upstream"],
                       "configuration_manifest": source_manifest["configuration_manifest"],
                       "source_manifest": "source-manifest.json",
                       "source_manifest_sha256": sha256(root / "source-manifest.json")},
    })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path,
                        default=Path(__file__).resolve().parents[2] / "data" / "loca")
    package(parser.parse_args().package)
