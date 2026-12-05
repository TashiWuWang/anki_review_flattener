# 复习量展平器（anki_review_flattener）

Anki 插件：按 FSRS 保留率把未来 N 天的复习卡双向展平（削峰 + 填谷），使每日复习量相对稳定。

## 功能

- 扫描目标牌组及子牌组在窗口期内的复习卡，含逾期积压
- 按保留率从低到高排序，优先安排最该复习的卡
- 干跑模式：先预览每日数量变化，确认后再写入
- 撤销历史：记录最近 10 批调整，支持按批次回滚
- 所有 Anki-Connect 调用放在后台线程，界面不卡顿

## 环境

- Anki，且已安装 AnkiConnect 插件（监听 `127.0.0.1:8765`）
- 插件版本：`2.0.0`

## 安装

把本仓库的 `anki_review_flattener` 目录放到 Anki 插件目录，重启 Anki。

- Windows：`%APPDATA%\Anki2\addons21\anki_review_flattener`
- macOS：`~/Library/Application Support/Anki2/addons21/anki_review_flattener`
- Linux：`~/.local/share/Anki2/addons21/anki_review_flattener`

## 使用

1. 从「工具 > 复习量展平器...」打开窗口；也可在牌组右键菜单选「展平本牌组...」。
2. 设置窗口天数、牌组深度、目标牌组，点「模拟展平」查看展平前 / 展平后 / 变化。
3. 默认开启干跑模式，只模拟不写入。确认方案后取消勾选「干跑模式」，再点「应用此方案」。
4. 需要回退时，在「撤销历史」选择批次，点「回滚所选批次」。

## 实现说明

- 写入走 Anki 原生调度命令 `setDueDate`。Anki 26+ / 新版 AnkiConnect 把 `due` 等列为 protected state，直接写字段会被拒绝。
- FSRS 开启时 Anki 会同步调整间隔（`elapsed + days`），这是官方行为；后续调度依据 `memory_state`，记忆状态不受影响。
- 保留率计算：`R = (1 + FACTOR * t / S) ^ DECAY`，其中 `DECAY = -0.5`、`FACTOR = 19/81`。
- 设置与回滚日志通过 AnkiConnect 的 media 文件保存，随 Anki 集合同步。

## 文件

- `__init__.py`：插件主逻辑与界面
- `manifest.json` / `meta.json`：Anki 插件元数据
