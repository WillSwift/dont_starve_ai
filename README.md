# DontStarveAI

面向 Steam 单机《饥荒：巨人国》的本地生存智能体。长期目标是从新角色出发，自主采集、制作、探索、管理食物、建设基地、战斗并连续度过四季。

**V0.1 开发中。** 已有 Windows 窗口与画面观察、WASAPI Loopback、按需截图和离线回归。实机验收进度见 [V0.1 验证记录](docs/v0.1-validation.md)。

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

## V0.1 只读运行

使用 Python 3.13.12。项目虚拟环境缺少依赖时，可安装已验证的发行包。

```powershell
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m dontstarve_ai windows
.\.venv\Scripts\python.exe -m dontstarve_ai audio-devices
```

在本机交互式桌面手动打开单机游戏。使用窗口列表返回的句柄和所选播放端点编号替换命令中的示例值。

```powershell
.\.venv\Scripts\python.exe -m dontstarve_ai observe --hwnd 0x12345 --audio-device 10 --preview --save --delay 5 --seconds 60
```

在倒计时内切回游戏窗口，并让客户区完整显示在单个显示器内。预览避免覆盖游戏。失焦、遮挡、最小化或窗口重建时，旧帧失效。去掉 `--audio-device` 可只采集画面。音频为所选端点混音，默认不保存原始数据。

`--save` 请求保存首帧。预览中的按钮会安排三秒后截图，给操作员留出手动切回游戏的时间。截图、`observe.jsonl` 和 `report.json` 位于 `runs/<run_id>/`。日志包含事件、原因、UTC 和单调时间，可关联截图、帧及输入请求。基准测试填写游戏版本，以 1280×720 连续观察 600 秒并同时开启音频和预览，另保存纯游戏基线。性能目标与实测记录分列。当前实际游戏验收尚未完成。

## 键鼠测试

真实键鼠测试须另行取得用户对目标、动作和时长的确认，再在一次性的 `input-test` 入口键入 `ENABLE`。当前入口支持单次点击或指定键短按，持续按键在异常释放验证通过前禁用。全局急停为 Ctrl+Alt+F10。测试结束或锁定后须重新检查目标并显式启用。如报告未确认释放，先人工确认对应键或鼠标按钮已释放。

获准后先在专用受控窗口演练。`.\.venv\Scripts\python.exe -m dontstarve_ai.rehearsal` 演练一次 A 键短按，加 `--click` 演练一次点击。窗口接收记录和系统发送回执写入 `input-test.jsonl`，`input-report.json` 分列两个时点。该入口不会启动游戏。

## 项目导航

- [开发规则与安全边界](AGENTS.md)
- [模块架构、开发路线与验收](docs/roadmap.md)
- [游戏知识库与录入方法](knowledge/README.md)
- [OpenSpec 配置](openspec/config.yaml) 使用 spec-driven。重要变更放在 openspec/changes/，已生效规范放在 openspec/specs/。

运行产物存放于 runs/，原始攻略存放于 knowledge/raw/，两者均仅保留在本机。Git 忽略规则对已暂存的文件不追溯生效，提交前检查 `git diff --cached --name-only`。
