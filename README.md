# DontStarveAI

面向 Steam 单机《饥荒：巨人国》的本地生存智能体。长期目标是从新角色出发，自主采集、制作、探索、管理食物、建设基地、战斗并连续度过四季。

已提供 V0.2 本地视觉识别、V0.4 至 V0.6 离线任务回放及 V1.0 合成四季证据核验。真实观察与动作验收仍待本机复核。[本机验收顺序](docs/roadmap.md#本机验收顺序)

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

**实机游戏输入已锁定。** 角色死亡事件后，命令行与安全进程均拒绝游戏动作。以下参数说明供后续验收使用。专用窗口可运行 `.\.venv\Scripts\python.exe -B -m dontstarve_ai.pause_rehearsal`，通过内部显示事件演练暂停和失败告警。实测范围见 [验证记录](docs/v0.1-validation.md)。

真实键鼠测试须另行取得用户对目标、动作和时长的确认，再在一次性的 `input-test` 入口键入 `ENABLE`。当前入口支持单击、方向键短按和单次有界方向键。仅在授权覆盖保持动作时使用 `--hold` 和 `--hold-ms`，可选 W、A、S、D，时长 1 至 500 毫秒。全局急停为 Ctrl+Alt+F10。动作入口保存前后客户区截图，释放后复查按键状态，需人工核对角色响应。测试结束或锁定后须重新检查目标并显式启用。如报告未确认释放，先人工确认对应键或鼠标按钮已释放。

获准后先在专用受控窗口演练。`.\.venv\Scripts\python.exe -m dontstarve_ai.rehearsal` 演练一次 A 键短按，加 `--click` 演练一次点击。窗口接收记录和系统发送回执写入 `input-test.jsonl`，`input-report.json` 分列两个时点。该入口不会启动游戏。

`.\.venv\Scripts\python.exe -m dontstarve_ai.rehearsal --diagnose` 打开短暂的只读窗口，检查焦点、完整性级别、键盘布局映射、消息队列及输入法隔离。诊断不创建输入进程。诊断和 A 键演练会暂时解除本程序演练窗口的输入法关联，退出时恢复并核对，不改变系统键盘布局或游戏窗口设置。

演练和只读诊断会同时打开「饥荒智能体输入演练」和「饥荒智能体旁路监测」。请保持前者在前台，后者仅监听，勿点击或关闭。程序先用非键鼠消息验证两个窗口的消息队列和处理函数。真实演练中，目标必须按顺序收到同一标记的按下和释放。输入法处理过的按下消息仅用于排查。旁路收到带标记的测试按键或按钮消息、监听失效或释放后仍检测到按下状态均判失败。测试不向其他窗口补发释放。

目标接收延迟从请求发起算到窗口收到释放，只有通过的完整动作才计一个样本。发送回执后至少等待 500 毫秒再检查目标和按下状态。该检查仅反映采样时刻，旁路监测只覆盖本程序创建的旁路窗口。

演练默认单次、限时 12 秒。分组采样仅供已单独授权的双窗口测试，在演练命令后加 `--samples N`，每组 2 至 15 次同一动作，整组限时 30 秒。启用时须输入 `ENABLE N`，其中 N 与获准的次数一致。每次获取新画面，前一次发送确认后至少等待 1.1 秒，核对目标回执、旁路消息和释放状态才提交下一次请求。任一失败须停止，不自动补测。分组功能仅用于演练。

故障演练使用 `.\.venv\Scripts\python.exe -B -m dontstarve_ai.rehearsal --fault 场景`。每次只运行一类。日志见本次运行目录下的 `fault.jsonl`、`safety.jsonl` 和 `fault-report.json`。

| 场景参数 | 操作与范围 |
| --- | --- |
| `focus`、`resize`、`heartbeat`、`exit` | 每类 20 次，使用拒绝发送的后端。保持演练窗口可见，程序自动制造故障。 |
| `hotkey` | 由操作员按窗口提示按下并松开 Ctrl+Alt+F10 共 20 次。关闭窗口可中止。 |
| `cleanup-key`、`cleanup-mouse` | 真实 A 键或左键按下后立即触发异常清理，每类 10 次。须单独授权并按提示确认，急停为 Ctrl+Alt+F10。 |

## V0.3 离线回放

`action-replay` 使用只读视觉日志复查动作前提、预期效果、新帧确认、超时及有限重试。使用方法见 [V0.3 离线动作回放](docs/v0.3-replay.md)。

## V0.4 离线资源采集与制作

使用 `task-replay` 从只读视觉轨迹验证库存、资源定位、采集和制作意图。三次合成开局与本机验收要求见 [V0.4 复现记录](docs/v0.4-task-replay.md)。

## V0.5 离线生存回放

使用 `survival-replay` 核对食物、照明和可见出口的调度，以及前三夜的证据。见 [V0.5 复现记录](docs/v0.5-survival-replay.md)。

## V0.6 离线基地与撤离

使用 `base-replay` 逐帧核对放置、到访、归返和危险撤离。见 [V0.6 复现记录](docs/v0.6-base-replay.md)。

## V1.0 合成四季证据核验

使用 `season-audit` 核对合成世界的逐日证据、四季相序及跨周期首日。见 [四季证据说明](docs/v1.0-season-audit.md)。

## 项目导航

- [开发规则与安全边界](AGENTS.md)
- [模块架构、开发路线与验收](docs/roadmap.md)
- [游戏知识库与录入方法](knowledge/README.md)
- [OpenSpec 配置](openspec/config.yaml) 使用 spec-driven。重要变更放在 openspec/changes/，已生效规范放在 openspec/specs/。

运行产物存放于 runs/，原始攻略存放于 knowledge/raw/，两者均仅保留在本机。Git 忽略规则对已暂存的文件不追溯生效，提交前检查 `git diff --cached --name-only`。
