# Agent Window Switcher

## 用法

工作目录：`/home/r/tmp/wm-switcher`

1. 启动守护进程（每 0.5s 轮询状态）
```bash
python3 agent_window_switcher.py daemon
```

2. 安装全局快捷键 `F5`（通过 `xbindkeys`）
```bash
python3 agent_window_switcher.py install-hotkey
```

3. 手动触发一次切换（等价按一次 F5）
```bash
python3 agent_window_switcher.py switch
```

4. 查看当前内部状态
```bash
python3 agent_window_switcher.py status
```

可选环境变量：
- `AGENT_SWITCHER_STATE_FILE`：覆盖状态文件路径。
- 默认状态文件：`./.state/agent-window-switcher/state.json`

---

## 核心业务逻辑

### A. 后台状态监控（daemon）

守护进程每 0.5 秒读取一次 agent 快照（`opencode/codex/claude`）：

- 当某实例发生状态跳变：`WORKING -> IDLE` 或 `WORKING -> WAITING_USER_INPUT`
  - 标记为“待用户查看”（`need_review=true`）
  - 记录时间戳（`completed_at`）
  - 如果该实例窗口未带 `urgency`，则设置 `urgency`

- 每轮都会检测当前焦点窗口
  - 如果焦点落在某个已标记“待用户查看”的 agent 窗口上
  - 立即清除该标记（视为用户已查看）

### B. 按下切换键（F5）后的行为

按下 F5 会触发一次 `switch`，切换目标按优先级选择：

1. 优先“待用户查看”的窗口
- 从 `need_review=true` 的窗口中选择 `completed_at` 最新的一个
- 切换过去后，清除该窗口的 `need_review`

2. 若没有“待用户查看”窗口
- 在空闲窗口集合（`IDLE/WAITING_USER_INPUT`）中按内部游标循环切换
- 每按一次 F5，游标前进一位

3. 若没有可切换窗口
- 本次不执行切换

### C. 切换执行

- 首选：`wmctrl -ia <window_id>`
- 回退：`xdotool windowactivate <window_id>`

