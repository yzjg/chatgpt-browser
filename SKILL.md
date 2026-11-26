---
name: chatgpt-browser
description: 通过常驻 Chrome（CDP）向已登录的 ChatGPT 网页提一个问题，拿到完整回答并保存成文件；适合批量采集 ChatGPT 联网搜索结果。
read_when:
  - 需要向已登录的 ChatGPT 网页提一个问题并拿到完整回答
  - 需要把 ChatGPT 回答保存成 markdown、json 或 raw 文件
metadata: {"clawdbot":{"emoji":"💬","requires":{"bins":["python3"]}}}
allowed-tools: Bash(chatgpt-browser:*)
---

# chatgpt-browser

通过常驻 Chrome（CDP 调试端口）打开 ChatGPT 网页，把调用方提供的问题发进去，等回答写完，再把完整回答保存成文件。脚本只连已登录的 Chrome，不自己登录，也不改 ChatGPT 的任何设置。

## 输入

调用方提供一份 JSON，通过 stdin 或第一个参数传给 `query.py`：

| 字段 | 必填 | 说明 |
|---|---|---|
| `question` | 是 | 发给 ChatGPT 的完整问题 |
| `output` | 否 | 回答保存路径（绝对路径）；不传时只在 stdout 输出 |
| `format` | 否 | `json`、`markdown` 或 `raw`，默认 `json` |
| `cdp_port` | 是 | 已登录 ChatGPT 的常驻 Chrome 的 CDP 调试端口 |
| `attempts` | 否 | 总尝试次数，默认 3（也可用环境变量 `CHATGPT_QUERY_ATTEMPTS`）；每次失败都关掉本次的 tab，退避 5s / 10s / 20s…（封顶 60s）后开新 tab 重来 |
| `max_wait` | 否 | 每次等回答的最长秒数，默认 2400 |
| `links` | 否 | `true` 时回答里的链接按 Markdown `[文字](地址)` 保留（去掉 ChatGPT 自动加的 `utm_source=chatgpt.com`）；默认 `false`，只取页面上显示的文字，链接地址会丢 |

`cdp_port` 是连接 Chrome 的字段，指定后直连该端口。源码里另有一个可选的 `browser_profile` 是旧版遗留回退，不在本能力输入内，传了也会被 `cdp_port` 覆盖，调用方一律用 `cdp_port`。

## 前置条件

- `python3`（本机已验证 anaconda3 的 python3 可 `from playwright.sync_api import sync_playwright`）。
- `playwright` 已安装（`pip install playwright`；CDP 连接模式只用 Python 包连外部 Chrome，无需 `playwright install chromium`）。
- 一个已登录 ChatGPT 的常驻 Chrome，并且开着 CDP 调试端口（课程第 4 课搭建，跑在 Linux 服务器上）。

## 执行步骤

1. 把 `{question, output, format, cdp_port}` 组成一份 JSON。
2. 运行：
   ```bash
   echo '{"question":"要问的完整问题","output":"/abs/path/result.md","format":"markdown","cdp_port":9224}' \
     | python3 /Users/yuzhijian/.openclaw/skills/chatgpt-browser/query.py
   ```
3. 等脚本跑完，读 stdout 的 JSON。

## 阶段产物与放行门槛

脚本内部依次：连 Chrome → 拿同端口共用的输入锁 → 开一个归本进程的新 tab（按 CDP targetId 认领）→ 打开 chatgpt.com，确认是空白新对话、已登录 → 清空输入框（ChatGPT 会把别处没发出去的草稿恢复进新 tab）→ 填问题并逐字核对 → 点发送、记下本 tab 的对话 id → 释放输入锁 → 核对页面里恰好一条提问且就是本次的提问 → 等回答写完（停止按钮连续消失 + 回答下方出现整条回答的 Copy 按钮 + 文本稳定；回答区还只有 "ChatGPT" / "Thinking" / "正在思考" 之类占位文字时不算完成）→ 提取回答 → 按 targetId 只关本进程开的这个 tab → 按格式写文件 → 断开 Playwright 连接（不关 Chrome）。

多个进程可同时调用：只有"开 tab → 输入 → 提交"这一段排队，提交后各自在自己的 tab 里并行等回答，互不读写对方的 tab。被 SIGTERM / SIGHUP / Ctrl-C 打断时先关掉本进程的 tab 再退出；被强杀没来得及关的 tab 登记在 `tmp/tabs/`，下次运行时确认原进程已不在后补关。

- 成功时 stdout 返回（单行 JSON）：
  ```json
  {"answer": "ChatGPT 完整回答", "question": "原问题", "conversation": "本次对话 id", "output": "/abs/path/result.md"}
  ```
  不传 `output` 时返回里没有 `output` 字段，回答只在 stdout。
- 失败时 stdout 返回 `{"error": "真实错误原因"}`，退出码 1，`output` 文件不写。调用方看到 `error` 字段就判失败，不要把假内容当下游输入。
- 账号额度用完返回 `{"error": ..., "code": "usage_limit"}`，没登录返回 `{"error": ..., "code": "not_logged_in"}`：这两种重试没用，脚本不重试，调用方也不必再重试。

## 失败边界

- 不修改 ChatGPT 网页上的任何设置（模型选择、Custom Instructions 等）。
- 目标 URL 固定 `https://chatgpt.com`，不换。
- 遇到 Turnstile / "请稍候" 验证码或 loading 屏：脚本截图留存（写入本 Skill 的 `tmp/`）并返回错误跳过该次，不硬闯。
- 脚本只关自己开的那个 tab（按 targetId，成功、失败、重试前都关），不按 URL / 序号关 tab，不切换、刷新、关闭用户或其他进程的 tab；结束后只断开 Playwright 连接，绝不关闭常驻 Chrome。
- 所有截图、中间文件只写入 `/Users/yuzhijian/.openclaw/skills/chatgpt-browser/tmp/`，不写 `/tmp/`。
- 问题只能由调用方提供，本能力不自己生成业务问题。

## 关键文件路径

```text
/Users/yuzhijian/.openclaw/skills/chatgpt-browser/
├── SKILL.md          # 本文件
├── README.md         # 面向学生的使用说明
├── query.py          # 单次查询入口（解析输入、跑查询、写输出）
├── connect_cdp.py    # CDP 连接工具（连常驻 Chrome、安全开新 tab）
└── tmp/              # 截图与中间文件（自动创建，禁写 /tmp/）
```

## 已验证事项

- 输入 `question / output / format / cdp_port` 与源码一致；`cdp_port` 为主连接字段（`query.py` 里 `if cdp_port:` 优先于 `elif browser_profile:`）。
- `playwright` 在本机 `python3`（anaconda3）可正常 `import`。
- 截图路径已从 `/tmp/` 改为本 Skill 的 `tmp/`，并自动建目录。
- 失败路径返回 `{"error": ...}` JSON、退出码 1，并保留真实错误原因（已用不可达端口 9999 实测）。
- 2026-11-22 在本机 9222 常驻 Chrome 上实测跑通，用户原有的 20 个页面每次测试前后都没变：
  - 单次查询和 3 进程并发：各用各的 tab、各自对话，回答不串，用完都关；
  - 超时重试：每次换新 tab，旧 tab 关掉；
  - SIGTERM 中断：先关 tab 再退出；
  - kill -9：遗留的 tab 由下次运行补关；
  - 6,275 字和 54,664 字的长提问都能逐字输入；
  - argv 传参时 markdown 文件内容与 stdout 的 answer 一致。
