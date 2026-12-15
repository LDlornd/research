# 数据集资源包

第一次接入数据集时，请先阅读 [资源包转换指南：以 email-demo 为例](CONVERTING_DATASETS.md)。
该指南从原始任务、文件整理、适配接口讲到实验配置和验证；本文用于查阅当前包格式与迁移约定。

每个数据集使用一个独立资源目录。框架通过目录根部的 `dataset.json` 和 `index.json`
识别资源包，实验配置通过 `dataset.package` 显式选择目录。资源包可以单独搬动，
也可以放在仓库之外；资源路径必须相对包根目录，不能引用包外文件或链接。

目前支持以下资源包：

| 资源包 | 任务格式 | 内容 |
| --- | --- | --- |
| `data/skillsbench/` | `research-skillsbench-v1` | 原有 101 个 SkillsBench 任务及其资源 |
| `data/email-demo/` | `research-email-demo-v1` | 一个 RPA 邮件任务、rpa-email 技能和 desktop-hello 示例技能 |
| `data/loca/` | `research-loca-v1` | 固定官方版本的 LOCA 128K 配置，15 类任务、每类 5 个 seed，共 75 题 |

## 两个固定入口

`dataset.json` 描述整份包，必需字段如下：

```json
{
  "schema_version": 1,
  "id": "skillsbench",
  "version": "r1",
  "task_format": "research-skillsbench-v1"
}
```

`schema_version` 是包描述格式版本，`version` 是这批资源的版本。任务、技能、评分器或
输入数据变化后应更新资源版本。`task_format` 必须与配置的 loader 所支持的格式一致；
框架不会根据包中的字符串导入代码。可用 `provenance` 附加来源信息，两个现有包记录了
抽取前的 research 提交。固定索引名为 `index.json`，无需在包描述中重复配置。

`index.json` 的公共部分是 `schema_version: 1` 和非空 `tasks` 列表，每项必须有唯一且
可用于路径的 `id`。若提供 `task_count`，数值须与列表长度一致。其余任务字段由相应
适配器解释。公共读取只检查两个入口文件及基本字段，不要求大型素材已经下载。

SkillsBench 的一项索引示例：

```json
{
  "schema_version": 1,
  "tasks": [
    {
      "id": "3d-scan-calc",
      "task_file": "tasks/3d-scan-calc.md",
      "environment_dir": "environment/3d-scan-calc",
      "verifiler_dir": "verifier/3d-scan-calc",
      "oracle_dir": "oracle/3d-scan-calc",
      "skills_dir": "skills/3d-scan-calc",
      "skills": [
        {"name": "mesh-analysis", "relative_path": "mesh-analysis"}
      ],
      "extra_paths": []
    }
  ]
}
```

`verifiler_dir` 暂沿用现有字段名，目录使用 `verifier/`。SkillsBench 包内还有 `assets/`，
索引的 `extra_paths` 保留五个任务所需的额外资源。`source_task_dir` 是上游相对位置，
用于溯源，不作为本地资源入口。题目、Dockerfile、评分器和二进制素材按原内容迁移，
技能副本也先完整保留。

邮件包的索引只需一个任务项：

```json
{
  "schema_version": 1,
  "tasks": [
    {
      "id": "send-introduction-email",
      "task_file": "tasks/send-introduction-email.toml",
      "skills_dir": "skills/rpa_email"
    }
  ]
}
```

收件人、主题、指令和时限继续保存在原 TOML 任务文件中；评分仍由
`datasets.email_demo:evaluate` 读取工具执行证据。`desktop-hello` 供本地环境示例使用，
不增加新的邮件实验任务。

## 选择与准备

`config/datasets/skillsbench.toml` 中的资源包路径相对该 TOML 文件解析：

```toml
[dataset]
package = "../../data/skillsbench"
loader = "datasets.skillsbench:load_tasks"
prepare = "datasets.skillsbench:prepare_task"
setup = "datasets.skillsbench:setup_environment"
```

将完整目录搬到别处时，只修改 `package`。抽样、忽略列表和随机种子继续放在数据集
实验配置中；模型、环境、重复次数和输出目录仍由各自组件配置负责。

执行流程是：读取包描述与索引 → 用适配器加载任务 → 排除和抽样 → 准备选中任务的副本
→ 创建环境 → 注入技能 → 执行和评分。查看计划需要题目文件；未选任务的大型环境素材
不在此时检查，选中任务缺少资源时在准备阶段明确失败。框架目前不自动下载缺失资源。

`datasets/package.py` 负责包描述、公共索引校验和路径边界；各适配器负责具体任务格式。
底层 `materialize_skillsbench_task(index, id, destination)` 继续接受索引路径，但索引必须是
标准包的 `index.json`。任务元数据转换、镜像源设置、worker runtime 注入和技能隔离
继续作用于试验副本，包内原件不修改。邮件任务准备阶段也会保存实际任务和技能副本。

实验配置快照记录包 ID、版本、格式和两个入口的 SHA-256；任务准备会复核入口与题目
哈希，阻止计划生成后切换资源定义。运行期间应保持源数据稳定，当前不对所有大型素材
执行全量哈希。历史实验的源路径与本次迁移前不同，请使用新实验名，已有结果可继续查看。

## LOCA 128K

LOCA 使用官方 [loca-sandbox](https://github.com/hkust-nlp/LOCA-bench/tree/2b4a1c77bd65d83750372ee079a2e5c5d13cb27c)，
固定版本为 2b4a1c77bd65d83750372ee079a2e5c5d13cb27c。128K 配置包含 15 类环境、每类
5 个 seed，共 75 题。任务 ID 继续使用环境类名和 seed；不将官方配置的展示名称作为 ID。

数据包在 data/loca/，官方源码在 upstream/，source-manifest.json 记录逐文件 SHA-256。
题干从官方 TASK_INSTRUCTION 静态提取，查看计划不导入官方环境、不启动 Docker 或模型。
替换源码后，在项目根目录运行下面的资源生成命令；它只更新任务 JSON、索引和来源清单：

~~~bash
.venv/bin/python -m scripts.loca.package
~~~

每个 trial 创建一个官方 HTTP 服务容器，由官方 EnvironmentSession、MCPTool 和任务环境
负责初始化、工具调用和评分。research 的环境适配器只管理容器、转发 HTTP、保存评分和产物。
模型请求继续由现有 OpenHands runner 执行，agent/ 下的 events.jsonl、trace/、usage.jsonl、
result.json 以及共享用量账本保持现有记录路径。只支持无技能注入的 baseline。

运行方式沿用官方 root 容器，参考材料、任务源码、数据库与工具同处容器；不再声明它们对
Python 工具有操作系统级隔离。HTTP 端口由 Docker 分配，只绑定 127.0.0.1；使用普通容器
网络。依赖在镜像构建时安装，trial 不安装依赖；research 不额外重试有状态 HTTP 请求，
官方 MCP 内部行为保持原样。宿主机需要现有 research 虚拟环境（含 httpx==0.28.1）、
Docker Engine 和 Compose，且本地 Docker daemon 中已有下面构建出的镜像。

在 WSL 的 /home/lornd/projects/research 目录构建镜像；构建需要联网下载锁定依赖：

~~~bash
docker build --platform linux/amd64 -f data/loca/runtime/Dockerfile -t research-loca-sandbox:2b4a1c77bd65 .
~~~

镜像入口直接使用官方 gem.server.http_server，不修改官方 MCP 或评分器源码。Python 依赖
继续使用 requirements.lock 的哈希安装；包含官方 HTTP 服务需要的 FastAPI，以及官方
gem.envs 注册入口直接导入的 reasoning-gym==0.1.23 和其传递依赖。部分依赖只发布源码包，
因此镜像构建时安装 build-essential，并使用 build-requirements.lock 固定 setuptools/wheel，
关闭构建隔离以避免构建过程中另行解析 Python 构建依赖。它们已同步到 runtime/pyproject.toml、
uv.lock 和两个 requirements 锁文件；不安装到宿主 research 虚拟环境。Node 工具使用 package-lock.json，
通过官方 YAML 所需的 mcp-server-filesystem、mcp-server-memory 命令启动。

预览 75 个 trial，不调用模型：

~~~bash
.venv/bin/python -m evaluation --dataset config/datasets/loca.toml --environment config/environments/loca.toml --agent config/agents/openhands-loca.toml --evaluation config/evaluation/loca.toml --name loca-sandbox-128k --plan
~~~

现有的替身检查不启动 Docker 或模型，由用户按需执行：

~~~bash
.venv/bin/python -m scripts.loca.check
~~~

真实运行时的三题检查如下。它创建并销毁三个容器，写入各题工作区，调用官方 scorer，
不调用模型、不读取参考答案。预期三题都能发现完整的文件写入参数、成功写入探测文件、
以未完成任务获得官方零分；重复读取 score() 后评分请求计数仍为 1。

~~~bash
.venv/bin/python - <<'PY'
import asyncio
import json
import tempfile
from pathlib import Path
from datasets.loca import load_tasks, prepare_task, create_environment, setup_environment
from evaluation.contracts import TrialContext

IDS = ["CanvasArrangeExamS2LEnv-seed42", "WoocommerceStockAlertS2LEnv-seed42",
       "PayableInvoiceCheckerS2LEnv-seed42"]

async def main():
    Path("logs").mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="loca-sandbox-runtime-", dir="logs")).resolve()
    print("验证产物目录：", root, flush=True)
    for task in load_tasks(Path("data/loca/index.json"), IDS):
        output = root / task.id
        output.mkdir()
        prepared = prepare_task(task, output / "task", "baseline")
        env = create_environment(prepared.task_dir, output_dir=output)
        try:
            await env.start()
            await setup_environment(TrialContext(task, prepared, env, output, "baseline", 0))
            write = next(item["function"] for item in env.tool_schemas
                         if item["function"]["name"].endswith("_write_file"))
            schema = write["parameters"]
            assert schema["type"] == "object", schema
            assert {"path", "content"} <= set(schema.get("required", [])), schema
            result = await env.call_tool(write["name"], {
                "path": "/opt/loca/task/agent_workspace/loca-probe.txt",
                "content": "LOCA runtime validation only.",
            }, timeout=120)
            assert not result["is_error"], result
            await env.complete("Runtime validation: task intentionally unfinished.", timeout=120)
            score = await env.score()
            assert score["reward"] == 0, score
            assert await env.score() == score
            assert score["metrics"]["scorer_invocations"] == 1, score
            print(task.id, "工具调用通过；官方未完成评分：", score["reward"], flush=True)
        finally:
            await env.destroy()
        state = json.loads((output / "verifier/terminal-state.json").read_text())
        assert state["state"] == "destroyed", state
        assert state["scorer_invocations"] == 1, state
        assert (output / "verifier/server.log").is_file()
        assert (output / "verifier/runtime/agent_workspace/loca-probe.txt").is_file()

asyncio.run(main())
PY
~~~

验证通过后，可选用新实验名进行单题模型试跑。下面的命令会调用付费模型；需要现有模型
密钥，以及 RESEARCH_PROJECT_ID、RESEARCH_USER_ID 等用量记录配置：

~~~bash
.venv/bin/python -m evaluation --dataset config/datasets/loca.toml --environment config/environments/loca.toml --agent config/agents/openhands-loca.toml --evaluation config/evaluation/loca.toml --name loca-sandbox-canvas-seed42 --task CanvasArrangeExamS2LEnv-seed42
~~~

模型给出 claim_done 或普通最终回答时调用官方 evaluate，评分响应保存在
verifier/evaluation.json，score() 只读取缓存。步数耗尽或超时且未提交时不调用 scorer。
官方服务先关闭 MCP 数据库连接，再调用原有任务评分逻辑。research 区分合法零分与
HTTP、响应格式、明确的评分异常；上游未标记为异常的评分反馈保留官方语义和原始响应。
汇总主指标沿用 solve_rate_all，以计划 trial 数为分母。

verifier/ 下保存初始化记录、工具 schema、工具返回体、评分原始响应和终态计数；
server.log 是官方服务完整容器日志，runtime/ 是官方任务目录（含最终工作区、数据库、
参考材料和任务日志）的导出。未提交时不生成官方评分响应，启动失败时产物可能不完整。
官方服务启动后立即退出时，LOCA 后端会在回收容器前保存 server.log，并将日志路径附到
原始启动异常；查看它可以获得服务进程的实际 traceback。
销毁时先清理官方会话、保存日志与任务材料，再回收容器；清理失败会保留临时 Compose
路径并附到异常，允许对同一环境再次调用 await env.destroy()。

官方分支仅声明 ReAct 策略已校准；这里保留 research 的 OpenHands scaffold 和用量统计，
不将它等同于官方 runner 的完整复现。当前 agent 配置继续用于接入试跑，主 backbone
冻结前不作为正式基线。单题试跑后应检查 agent/events.jsonl、agent/trace/、
agent/usage.jsonl、agent/result.json 与 verifier/evaluation.json 是否齐全。

本次迁移仅完成代码与资源修改和静态复核，未执行测试、构建或模型调用。

## 技能注册中心与验证

注册中心仍是独立服务。运行哪个数据集，就让其扫描哪个包的 `skills/`：

```powershell
Set-Location D:\Projects\research
$env:SKILLS_DIR = (Resolve-Path .\data\skillsbench\skills).Path
uv run --project ..\skill_registry skill-registry
```

邮件示例将路径改为 `.\data\email-demo\skills`；本地 desktop-hello 示例也使用该包。
切换目录后重新启动服务，或在环境配置中指定对应的独立服务地址。设置步骤仍按任务
限制可用技能，服务提供的正文和资源必须与所选包一致。

在项目依赖已经准备好的 Python 3.12+ 环境中，从 research 根目录分别预览两个实验：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evaluation --dataset config\datasets\skillsbench.toml --environment config\environments\skillsbench.toml --agent config\agents\openhands.toml --evaluation config\evaluation\skillsbench.toml --name "skillsbench-package-check" --plan
.\.venv\Scripts\python.exe -X utf8 -m evaluation --dataset config\datasets\email-demo.toml --environment config\environments\email-demo.toml --agent config\agents\openhands-email.toml --evaluation config\evaluation\email-demo.toml --name "email-package-check" --plan
```

预期分别为 10 个任务、30 个 trial，以及 `send-introduction-email` 一个任务、一个 trial；
输出同时显示 `dataset_package` 和 `dataset_identity`。预览不调用模型、注册中心或
RPA 服务，也不启动 Docker。移除 `--plan` 后会调用付费模型；邮件实验会真实发信。

本次只调整资源组织和加载入口，未启用 LFS、发布资源包或重写 Git 历史。
