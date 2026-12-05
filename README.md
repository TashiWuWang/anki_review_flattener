# 复习量展平器（anki_review_flattener）

Anki 插件：按 FSRS 保留率把未来 N 天的复习卡双向展平（削峰 + 填谷），使每日复习量相对稳定。

## 功能

- 扫描目标牌组及子牌组在窗口期内的复习卡，含逾期积压
- 按保留率从低到高排序，优先安排最该复习的卡
- 默认排除暂停 / 埋藏卡，可勾选「包含暂停 / 埋藏卡」放宽范围
- 干跑模式：先预览每日数量变化，确认后再写入
- 撤销历史：只记录写入成功的卡，支持按批次回滚；部分失败可重试
- 连接失败时提供「重试连接」按钮，不会卡死界面
- 所有 Anki-Connect 调用放在后台线程，大牌组分批读取

## 环境

- Anki，且已安装 AnkiConnect 插件
- 插件版本：`2.0.0`
- AnkiConnect 端口、分批大小可在 `config.json` 修改（默认 `8765` / `200`）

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
5. 若启动时提示连不上 Anki-Connect，确认插件已启用后点「重试连接」；改过端口的话同步修改 `config.json`。

批量写入前建议先备份 Anki 集合，尤其是卡片量很大的牌组。

## 实现说明

- 写入走 Anki 原生调度命令 `setDueDate`。Anki 26+ / 新版 AnkiConnect 把 `due` 等列为 protected state，直接写字段会被拒绝。
- FSRS 开启时 Anki 会同步调整间隔（`elapsed + days`），这是官方行为；后续调度依据 `memory_state`，记忆状态不受影响。
- 保留率计算：`R = (1 + FACTOR * t / S) ^ DECAY`，其中 `DECAY = -0.5`、`FACTOR = 19/81`。
- 设置与回滚日志通过 AnkiConnect 的 media 文件保存，随 Anki 集合同步。
- 写入前重新标定 `today`，跨过 Anki 日界后旧方案会被拦截，避免整体偏移一天。
- 表格日期以标定 `today` 时的本地日期为锚点推算，适配非午夜日界线。
- 写入失败的卡不会进入撤销日志；回滚部分失败时保留批次供重试，异常会直接显示。

## 文件

- `__init__.py`：插件主逻辑与界面
- `config.json`：AnkiConnect 端口与分批大小
- `manifest.json` / `meta.json`：Anki 插件元数据
