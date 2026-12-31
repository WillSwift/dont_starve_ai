# 巨人国知识库

首批资料来自灰机 Wiki，范围为单机巨人国森林世界的基础生存。每个 JSON 文件为 UTF-8 数组，一条记录只陈述一件可独立验证的事。使用稳定的英文 ID 引用，避免以中文显示名关联。

来源的 `edition` 标注本库采用的适用版本，`scope` 说明从该页面取用的范围。同一单机词条可能还包含原版、海难与猪镇的信息。Wiki 可作为文献依据，条目的 `evidence` 留待对应版本实机复核后填写。项目推导的策略在 `location` 中注明。

| 文件 | 内容 | 专用字段 |
| --- | --- | --- |
| [sources.json](sources.json) | 来源 | title、locator、received_on、edition |
| [mechanics.json](mechanics.json) | 机制 | conditions、effect |
| [recipes.json](recipes.json) | 合成 | ingredients（物品 ID 与数量）、station、output（物品 ID 与数量） |
| [resources.json](resources.json) | 可见资源 | observation_field、method、output |
| [items.json](items.json) | 物品 | name、properties（数值附单位） |
| [creatures.json](creatures.json) | 生物与怪物 | trigger、behavior、response |
| [strategies.json](strategies.json) | 生存策略 | prerequisites、steps、abort_if、depends_on |

## 录入和核验

1. 先登记来源。每条来源含 id、status 和表中专用字段。locator 写链接或本地相对路径，日期用 YYYY-MM-DD。原件需要保留时在本地创建 raw/，避免提交整份攻略。
2. 版本 edition 取 DS_ROG（单机巨人国）、DST（联机版）、OTHER 或 UNKNOWN。来源不明时用 UNKNOWN，禁止从 DST 直接推断 DS_ROG。
3. 知识条目含 id、edition、source_id、location（章节、页码或时间点）、status、evidence 和专用字段。未知值用 null，不能把未知数字填成零。source_id 必须指向已登记来源。示意模板如下，不作为事实入库。

```json
{
  "id": "mechanic_example",
  "edition": "UNKNOWN",
  "source_id": "source_example",
  "location": "待补充",
  "status": "待确认",
  "evidence": [],
  "conditions": null,
  "effect": null
}
```

4. 新记录默认“待确认”。来源核实仅代表出处可靠。知识须在对应版本复核，evidence 记录日期、版本、前提、复现步骤、观察结果及截图或音频索引后方可标“已验证”。冲突时保留各自出处，退回“待确认”，注明差异。已证伪记录标“已否定”并保留依据。
5. 运行时只允许使用 DS_ROG 已验证知识，所依赖条目也须满足该条件。变更时检查 ID 唯一、引用完整、版本一致和证据可追溯。自动校验尚未实现。

V0.4 的树苗、地表燧石和斧头条目仍待巨人国实机复核。离线用例在 `scenarios/v0.4/` 声明独立的合成目录及假设，不能作为游戏知识证据。
