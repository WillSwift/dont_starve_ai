# DontStarveAI

面向 Steam 单机《饥荒：巨人国》的本地生存智能体。长期目标是从新角色出发，自主采集、制作、探索、管理食物、建设基地、战斗并连续度过四季。

**V0.0 仅包含项目约定、知识库骨架和开发计划。** 当前没有运行入口、游戏操作、识别模型或测试用例。无需启动 Steam。

## 本地检查

在项目根目录用 PowerShell 执行。直接指定虚拟环境解释器，无需激活。

```powershell
.\.venv\Scripts\python.exe -B -c "import sys; print(sys.version, sys.prefix)"
git status --short --branch
openspec --version
openspec list --json
openspec list --specs
```

核对 Python 3.13.12、项目下的 .venv、OpenSpec 2.5.0 和 JSON 中的项目根目录。若当前终端找不到命令，本机可执行 `& "$env:LOCALAPPDATA\Programs\openspec\openspec.exe" list --json`。空的变更和规范列表符合初始状态。

目标为 Windows 11，初始化时检测到 Windows 10 22H2（19045）。后续按实际测试机分别记录兼容性。硬件预算按 i7-7700HQ、8 GB、核显规划。

pytest 尚未安装。确认依赖并添加测试后，用 `.\.venv\Scripts\python.exe -m pytest -q` 运行离线回归。捕获、音频和输入后端均待选型。

## 项目导航

- [开发规则与安全边界](AGENTS.md)
- [模块架构、开发路线与验收](docs/roadmap.md)
- [游戏知识库与录入方法](knowledge/README.md)
- [OpenSpec 配置](openspec/config.yaml) 使用 spec-driven。重要变更放在 openspec/changes/，已生效规范放在 openspec/specs/。

运行产物未来统一写到 runs/。原始攻略放在 knowledge/raw/，两者均仅保留在本机。Git 忽略规则对已暂存的文件不追溯生效，首次提交前检查 `git diff --cached --name-only`。
