# chatgpt-browser

通过常驻 Chrome（CDP）向 ChatGPT 网页提问，并把完整回答保存成文件。适合批量采集 ChatGPT 的联网搜索结果。

## 目录结构

```text
chatgpt-browser/
  query.py         # 单次查询入口（Playwright Python 版）
  connect_cdp.py   # CDP 连接工具（连接常驻 Chrome、安全开新 tab）
```

## 学生需要准备什么

必需：

- `python3`
- `playwright`（`pip install playwright` 后执行 `playwright install chromium`）
- 一个**已登录 ChatGPT** 的常驻 Chrome，并且开着 CDP 调试端口（课程第 4 课搭建）

安装位置（与课程后续章节的引用路径保持一致）：

```bash
cd /Users/yuzhijian/.openclaw/skills
git clone https://github.com/libin257/chatgpt-browser.git
```

## 用法

`query.py` 接收一份 JSON（通过 stdin 或第一个参数传入）：

```json
{
  "question": "要发送给 ChatGPT 的完整问题",
  "output": "/absolute/path/result.md",
  "format": "markdown",
  "cdp_port": 9224
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `question` | 是 | 发送给 ChatGPT 的完整问题 |
| `output` | 否 | 回答的保存路径；不传时只在 stdout 输出 |
| `format` | 否 | `json`、`markdown` 或 `raw`，默认 `json` |
| `cdp_port` | 是 | 已登录 ChatGPT 的常驻 Chrome CDP 端口 |

示例：

```bash
echo '{"question":"什么是 SEO？用两句话回答","format":"markdown","cdp_port":9224}' \
  | python3 /Users/yuzhijian/.openclaw/skills/chatgpt-browser/query.py
```

成功时 stdout 返回：

```json
{
  "answer": "ChatGPT 原始回答",
  "question": "原问题",
  "output": "/absolute/path/result.md"
}
```

失败时返回：

```json
{
  "error": "错误信息"
}
```

## 使用约束

- 不要修改 ChatGPT 网页上的任何设置（模型选择、Custom Instructions 等）
- 目标 URL 固定为 `https://chatgpt.com`，禁止更换
- 遇到 Turnstile 验证码截图留存、跳过该次提问，不要硬闯
- 脚本结束后只断开 Playwright 连接，绝不关闭常驻 Chrome

## License

MIT
