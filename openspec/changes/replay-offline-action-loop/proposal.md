## Why

V0.3 需要在实机输入验收之前验证意图到画面效果的控制逻辑。V0.2 观察与标注提供可回放的带时效状态。

## What Changes

- 定义离线意图、前提、预期可见效果、超时和有限重试。
- 从 V0.2 JSONL 记录或等格式的测试轨迹回放执行意图、确认、超时与中止，并记录源帧。
- 真实游戏输入、自动规划和实机 V0.3 验收保留到另行授权且 V0.1 验收通过后。

## Capabilities

### New Capabilities

- `offline-action-loop`：回放意图与新画面效果确认。

### Modified Capabilities

无。

## Impact

增加独立离线 CLI 和回放测试，读取 V0.2 已有的视觉日志。
