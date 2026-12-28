# 数据包扩展表

封存以后补进来的表放在这里。`pack.json` 不登记它们，所以已封存项目的指纹不变，也不会自动用上。

## 启用

```
python -B -m startup.extensions enable 项目目录 arrivals     登记到项目目录的 extensions.json
python -B -m startup.extensions show 项目目录
python -B -m startup.extensions rows perception/packs/gbii-cb-6.22.0/extensions/arrivals.json
```

- 登记时核对数据包、模组指纹与该项目的启动交接包相同，并记下表的 sha256。表改动后须重新登记，否则拒绝使用。停用时删掉项目目录的 `extensions.json`。
- 启动数据里已有本方日程时以封存的为准，扩展表不用。
- 新开项目时，把 `rows` 的输出存成 `structured/reinforcements.json`，日程便直接进入封存。它只含可直接成立的到达项，撤回等仍须另抄。

## arrivals.json

各月到达表（Axis OOA、Soviet OOA）的逐项到达日、原文和算子 ID。由 `startup/arrivals_scan.py` 从模组抽取，重跑和核对的命令见该文件开头。

| 字段 | 含义 |
| --- | --- |
| `sheets[].entries[]` | 一段原文：`date`、`kind`、`text`（文字识别原样，有错字）、`at`（底图上的框）、`units`（算子 ID、名称、对应依据） |
| `kind` | arrival 到达；remove 撤回；exchange 换装；transfer 图间调动（几套图都在用时不执行）；emergency_pool、conditional、optional、available、other 要人判断 |
| `unmatched` | 原文写了、旁边却没有对上算子的部分 |
| `sheets[].unresolved` | 摆在表上、对不上原文的算子 |

适用范围：用全 GBII 与 Case Blue 各套图的初设（7.1+7.2）。别的初设会拒绝抽取。

## 还要人工抄录的

| 内容 | 从哪里抄 | 写到哪里 |
| --- | --- | --- |
| 入场格 | Case Blue 规则书 v2.04 第 1.8、1.8a–c（PDF 第 4、5 页），以及它引用的 GBII、EatG 地图地名 | 尚无登记处：`arrival_rules.calendar` 的 `entries` 参数已能接收 `{入场文字: [{hex, port, edge, when}]}`，盘面投影还没有读它的文件 |
| 撤回、换装、有条件的条目 | 本表的 `text`，以 `image` 底图为准；勘误在规则书 PDF 第 31 页 | 新项目写进 `structured/reinforcements.json`，撤回用 `kind: withdrawal` |
| 到达即在阵亡堆的坦克营 | Axis OOA Nov 1942（29 日）、Jan 1943（15 日）的 Note | 同上，按 Note 处理，不当作入场 |
