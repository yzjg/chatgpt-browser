#!/usr/bin/env python3
"""
ChatGPT Query Tool - 通过常驻 Chrome（CDP）操作已登录的 chatgpt.com 网页端

用法（stdin 或第一个参数传 JSON；传 "-" 或不传参数时读 stdin）：
  {"question": "...", "cdp_port": 9222}
可选字段：output（绝对路径）、format（json/markdown/raw，默认 json）、
  attempts（默认 3，也可用环境变量 CHATGPT_QUERY_ATTEMPTS）、max_wait（等回答的秒数，默认 2400）、
  screenshot（PNG 路径：回答完成后、关 tab 前给本 tab 截一张自查图，滚到最后一条回答开头；截图失败不算查询失败）、
  links（true 时回答里的链接按 Markdown [文字](地址) 保留，去掉 ChatGPT 加的 utm_source=chatgpt.com；
    默认 false，只取页面上显示的文字，链接地址会丢）、
  browser_profile（旧版遗留，传了 cdp_port 时不用）

并发：多个进程可同时调用。"开页→输入→提交"这一段用跨进程文件锁串行（同一个 Chrome 端口上
ChatGPT / Kimi / DeepSeek / Grok / Gemini 脚本共用一把锁，connect_cdp.cdp_input_lock），提交后释放锁，
各自在自己的 tab 里并行等回答（后台 tab 照常输出，已实测）。

每个进程只读写、只关闭自己开的那个 tab：
  1) 新 tab 按 CDP targetId 认领（connect_cdp.open_new_tab），输入前、提交前、读回答前都核对还是这个 tab
     （check_own_tab），结束时只关这个 tab（close_own_tab：page.close 不成功就按 targetId 走 /json/close，重试 3 次）；
  2) 提交前必须是空白新对话（路径里没有 /c/、页面上没有任何消息）；输入框先清空再写，写完逐字核对
     （实测 ChatGPT 会把没发出去 / 刚发出去的草稿恢复进新 tab 的输入框，必须清掉，否则会混进别的进程的提问）；
  3) 提交后记下本 tab 的对话 id（/c/<uuid>），等回答期间和读回答前对话 id 必须没变，
     页面里恰好一条提问且就是本进程发的那条，才取回答；
  4) 被 SIGTERM / SIGHUP / Ctrl-C 打断时先按 targetId 关掉本 tab 再退出；被 kill -9 之类强杀、没来得及关的 tab
     登记在 tmp/tabs/，下次运行时确认原进程已不在，再按 targetId 补关（只关仍停在 chatgpt.com 的那个）。

完成判定（实测 2026-11-22）：停止按钮消失 + 回答下方出现 "Copy" 操作按钮（或回合状态 complete）+ 长度连续两次不变。
  旧版认的 "Copy message" 是提问气泡上的按钮，回答还在生成时就有，会把没写完的回答当成完成，已弃用。

重试：每次失败都关掉本次的 tab，退避（5s、10s、20s…封顶 60s）后开新 tab 从头再来，共 attempts 次。
人机验证：chatgpt.com 停在 Cloudflare 验证页（"Just a moment..."，30 秒没过或刷新 6 次没过）时不再重试 ChatGPT，
  同一个问题改问 gemini-browser/query.py（同一 CDP 端口），成功结果多 "fallback": "gemini-browser"；Gemini 也失败才报错。

成功 stdout（单行 JSON）: {"answer": ..., "question": ..., "conversation": ..., ["output"], ["screenshot"]}
失败 stdout: {"error": "真实原因"}，退出码 1。失败不产出任何替代内容，output 文件只在成功时写。
账号额度用完（页面提示 reached our limit / too many requests 之类）时不重试，输出 {"error": ..., "code": "usage_limit"}；
未登录时也不重试，输出 {"error": ..., "code": "not_logged_in"}。
提问超过单条消息长度上限（红框 "The message you submitted was too long"）也不重试，输出 {"error": ..., "code": "message_too_long"}。
"""
import sys
import json
import time
import os
import re
import signal
import subprocess
import http.client
import traceback
from pathlib import Path

# 添加 connect_cdp 路径
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from connect_cdp import (connect_to_chrome, open_new_tab, get_cdp_port_from_profile,
                             check_own_tab, close_own_tab, page_owner_id, cdp_input_lock)
except ImportError:
    print(json.dumps({"error": "connect_cdp module not found"}))
    sys.exit(1)
import connect_cdp as _connect_cdp
_connect_cdp.TAB_REGISTRY_ENABLED = False   # 本脚本自己登记、补关 tab（tmp/tabs/），不用 connect_cdp 那套

CHATGPT_URL = "https://chatgpt.com/"
TMP_DIR = Path(__file__).resolve().parent / "tmp"
TAB_REG_DIR = TMP_DIR / "tabs"  # 本 Skill 开着的 tab 登记（进程被强杀时供下次补关）
DEFAULT_MAX_WAIT = 2400
SELECT_ALL = "ControlOrMeta+A"  # macOS 上 Control+A 不是全选（实测清不掉输入框）

# 实测（2026-11-22，9222 上已登录、英文界面）：
#   输入框 div.ProseMirror[contenteditable=true]（aria-label "Ask ChatGPT"），在 form[data-chatgpt-composer] 里；
#   有字时才出现 button[aria-label="Send"]，生成中出现 button[aria-label="Stop"]；提交后 URL 变成 /c/<uuid>；
#   提问是 [data-chatgpt-search-unit-key$=":user"]（气泡 div[data-user-message-bubble=true]），回答是
#   [data-chatgpt-search-unit-key$=":assistant"]（innerText 开头带读屏标题 "ChatGPT said:"）；
#   回答写完后，回答下面才出现一排操作按钮（Copy / 赞 / 踩 / Read aloud / Share / More actions），
#   这排按钮不在回答节点里，而是和提问、回答并列挂在同一个 div[data-talvt-turn-state] 下，
#   该节点的 data-talvt-turn-state 从 in_progress 变成 complete；提问气泡上的 "Copy message / Edit message"
#   生成中就在，不能当完成标记。气泡显示时会去掉 ``` 围栏行（连同语言名）和行内代码的反引号。
_JS_COMMON = r"""
  const visible = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const outer = sel => { const all = [...document.querySelectorAll(sel)]; return all.filter(e => !all.some(o => o !== e && o.contains(e))); };
  const pick = (a, b) => { const x = outer(a); return x.length ? x : outer(b); };
  const users = pick('[data-chatgpt-search-unit-key$=":user"]', '[data-message-author-role="user"]');
  const assts = pick('[data-chatgpt-search-unit-key$=":assistant"]', '[data-message-author-role="assistant"]');
  const strip = t => (t || '').replace(/^\s*(ChatGPT said:|ChatGPT 说[:：])\s*/, '');
"""

STATE_JS = "() => {" + _JS_COMMON + r"""
  const last = assts[assts.length - 1];
  let len = 0;
  for (const a of assts) len += strip(a.innerText).trim().length;
  const turnEl = last ? last.closest('[data-talvt-turn-state]') : null;
  // 完成标记：文档顺序在最后一条回答之后、且不在任何提问 / 回答 / 代码块里的整条回答 Copy 按钮
  // （排除提问气泡上的 "Copy message" 和代码块的复制按钮）。
  let asstCopy = false;
  if (last) {
    asstCopy = [...document.querySelectorAll('button')].some(b => {
      if (!(last.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)) return false;
      if (b.closest('pre') || assts.some(a => a.contains(b)) || users.some(u => u.contains(b))) return false;
      if (b.getAttribute('data-testid') === 'copy-turn-action-button') return true;
      return /^(copy|copy response|copy reply|复制|复制回复)$/i.test((b.getAttribute('aria-label') || '').trim());
    });
  }
  const stop = [...document.querySelectorAll('button')].some(b => {
    if (!visible(b)) return false;
    if (b.getAttribute('data-testid') === 'stop-button') return true;
    const lab = (b.getAttribute('aria-label') || '').trim();
    return /^(stop|停止)/i.test(lab) && !/dictat|voice|record|听写|语音|录音/i.test(lab);
  });
  return {
    path: location.pathname,
    users: users.length,
    assistants: assts.length,
    len,
    head: last ? strip(last.innerText).trim().slice(0, 60) : '',
    turnState: turnEl ? (turnEl.getAttribute('data-talvt-turn-state') || '') : '',
    asstCopy,
    stop,
  };
}"""

# texts 始终是页面上显示的文字（innerText 不含链接地址），额度 / 出错判断都用它。
# keepLinks=true 时另外返回 linked：回答里的链接按 Markdown [文字](地址) 读出来（get-dev-info 要拿 YouTube / 官网地址）。
#   做法：在每个可见的站外 http(s) 链接前临时插一个 span（display 跟链接一样，换行和原来一致），里面写好
#   [文字](地址)，链接本身临时 display:none，读完 innerText 立刻原样复原；都在同一个同步任务里，页面来不及重绘。
#   地址去掉 ChatGPT 自己加的 utm_source=chatgpt.com，括号转成 %28 / %29，免得截断 Markdown 链接。
ANSWER_JS = "(keepLinks) => {" + _JS_COMMON + r"""
  const texts = assts.map(a => strip(a.innerText).trim());
  if (!keepLinks) return {path: location.pathname, users: users.length, texts};
  const clean = h => {
    try {
      const u = new URL(h, location.href);
      if (!/^https?:$/.test(u.protocol) || u.origin === location.origin) return '';
      return u.href.replace(/([?&])utm_source=chatgpt\.com(?=[&#]|$)&?/, (m, p) => m.endsWith('&') ? p : '')
                   .replace(/\(/g, '%28').replace(/\)/g, '%29');
    } catch (e) { return ''; }
  };
  const done = [];
  let linked = null, links = 0, linkErr = '';
  try {
    for (const el of assts) for (const a of el.querySelectorAll('a[href]')) {
      const href = clean(a.getAttribute('href'));
      if (!href || !visible(a)) continue;
      const t = (a.innerText || '').replace(/[\[\]]/g, '').replace(/\s+/g, ' ').trim();
      const span = document.createElement('span');
      span.style.setProperty('display', getComputedStyle(a).display, 'important');
      span.style.setProperty('text-transform', 'none', 'important');
      span.textContent = !t || clean(t) === href ? href : `[${t}](${href})`;
      a.parentNode.insertBefore(span, a);
      // 链接的 style 只用 setAttribute 改：用 a.style 改过再 removeAttribute，Chrome 会留下空的 style=""
      const st = a.getAttribute('style');
      done.push([a, span, st]);
      a.setAttribute('style', (st ? st.replace(/;?\s*$/, '; ') : '') + 'display: none !important');
      links++;
    }
    linked = assts.map(a => strip(a.innerText).trim());
  } catch (e) {
    linkErr = String((e && e.message) || e);
  } finally {
    for (const [a, span, st] of done.reverse()) {
      span.remove();
      if (st === null) a.removeAttribute('style'); else a.setAttribute('style', st);
    }
  }
  return {path: location.pathname, users: users.length, texts, linked, links, linkErr};
}"""

# 长提问在气泡里默认是折叠的（实测 2026-11-22：只显示前约 1 万字 + "…" + 气泡里的 "Show more" 按钮，
# innerText / textContent 也只有这一截；点开后按钮变成 "Show less"，气泡里才是完整提问）。
_JS_MORE = r"""
  const moreBtn = u => [...u.querySelectorAll('button')].find(x => {
    const t = ((x.innerText || '').trim() || (x.getAttribute('aria-label') || '').trim());
    return visible(x) && t.length < 20 && /^(show more|显示更多|查看更多|展开)/i.test(t);
  });
"""

BUBBLE_JS = "() => {" + _JS_COMMON + _JS_MORE + r"""
  return users.map(u => {
    const b = u.querySelector('[data-user-message-bubble="true"]') || u;
    return {inner: b.innerText || '', content: b.textContent || '', more: !!moreBtn(u)};
  });
}"""

# 只在本 tab 恰好一条提问时，点开这条提问自己的 "Show more"（页面内 click，不发真实键鼠事件）
EXPAND_JS = "() => {" + _JS_COMMON + _JS_MORE + r"""
  if (users.length !== 1) return 'users=' + users.length;
  const b = moreBtn(users[0]);
  if (!b) return 'no-button';
  b.click();
  return 'clicked';
}"""

LOGIN_JS = r"""() => {
  const visible = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  return [...document.querySelectorAll('[data-testid="login-button"], button, a')].filter(visible)
    .some(e => e.getAttribute('data-testid') === 'login-button' || /^\s*(log ?in|登录)\s*$/i.test(e.innerText || ''));
}"""

# 额度用完的提示（只在失败路径上扫，且只扫短小的可见文字块，跳过提问、输入框、侧栏历史标题，避免误判）。
# "Responses will use another model until your limit resets" 这类只是降级到别的模型，照常能答，不算额度用完。
LIMIT_HARD_RE = (
    r"you['’]ve (reached|hit) (our|the|your) .{0,40}limit"
    r"|usage (cap|limit) (reached|exceeded)|reached .{0,20}usage cap"
    r"|too many requests"
    r"|limit resets? (at|after|in)"
    r"|已达到.{0,20}(上限|限额)|(次数|额度)已?用完|请求过多"
)
LIMIT_SOFT_RE = r"another model|other model|其他模型|切换.{0,6}模型"
# 提问超过 ChatGPT 单条消息长度上限（Free 账号 124 KB 提示词实测：红框 "The message you submitted was too long"，
# 不会生成对话 id）。重试没用，标 code=message_too_long，调用方可改用别的模型（如 gemini-browser）
TOO_LONG_RE = r"message you submitted was too long|消息(过长|太长)"
LIMIT_ANSWER_RE = re.compile(
    r"\s*(you['’]ve (reached|hit) (our|the|your) .{0,40}limit|too many requests in|已达到.{0,20}(上限|限额))", re.I)
ERROR_ANSWER_RE = re.compile(
    r"\s*(something went wrong|an error occurred|there was an error|network error|error in message stream"
    r"|hmm\.*\s*something seems to have gone wrong|出错了|发生错误|网络错误)", re.I)
# 回答区只有占位文字（只有 "ChatGPT" 标题、思考中、搜索中、"Thought for 12s" 之类）= 正文还没开始写。
# 旧版曾在这个阶段把 "正在思考" 当成回答提前收尾（2026-08 trends / amyhunt classify 事故）。
PLACEHOLDER_RE = re.compile(
    r"\s*(chatgpt|thinking|reasoning|searching( the web)?|thought for [^\n]{0,20}"
    r"|正在思考|思考中|正在生成|生成中|正在搜索|搜索中|已思考[^\n]{0,20})\s*[.…。]*\s*", re.I)

LIMIT_JS = "(args) => {" + _JS_COMMON + r"""
  const hard = new RegExp(args.hard, 'i');
  const soft = new RegExp(args.soft, 'i');
  const skip = e => e.closest('[data-chatgpt-search-unit-key$=":user"], [data-message-author-role="user"], '
    + '[data-chatgpt-search-unit-key$=":assistant"], [data-message-author-role="assistant"], '
    + '[contenteditable="true"], nav, aside, [role="navigation"]');
  const hits = [], softs = [];
  const check = t => {
    t = (t || '').replace(/\s+/g, ' ').trim();
    if (!t || t.length >= 300) return;
    if (soft.test(t)) { if (softs.length < 3 && !softs.includes(t.slice(0, 200))) softs.push(t.slice(0, 200)); return; }
    if (hard.test(t) && hits.length < 3) hits.push(t.slice(0, 200));
  };
  for (const a of assts) check(strip(a.innerText));  // 整条回答就是一句额度提示的情况
  for (const e of document.querySelectorAll('div, span, p, h1, h2, h3, li')) {
    if (e.childElementCount > 3 || !visible(e) || skip(e)) continue;
    check(e.innerText);
    if (hits.length >= 3) break;
  }
  return {hits, softs};
}"""

_PICK_EDITOR_JS = r"""
  const _a = document.querySelectorAll('#prompt-textarea, textarea[name="prompt-textarea"], div.ProseMirror[contenteditable="true"]');
  let el = null;
  for (const e of _a) { if (e.isContentEditable) { el = e; break; } }
  if (!el) { for (const e of _a) { if (e.offsetWidth > 0 && e.offsetHeight > 0) { el = e; break; } } }
  el = el || _a[0];
"""

SEND_SELECTORS = (
    'form[data-chatgpt-composer] button[aria-label="Send"]',
    'form[data-chatgpt-composer] button[aria-label="Send prompt"]',
    'button[data-testid="send-button"]',
    '#composer-submit-button:not([aria-label^="Stop"])',
    'form[data-chatgpt-composer] button[aria-label*="Send"]',
    'form button[aria-label*="发送"]',
)


class UsageLimitError(RuntimeError):
    """ChatGPT 账号额度用完：重试没有意义，直接失败并在输出里标 code=usage_limit。"""


class MessageTooLongError(RuntimeError):
    """提问超过 ChatGPT 单条消息长度上限：重试没有意义，直接失败并在输出里标 code=message_too_long。"""


class NotLoggedInError(RuntimeError):
    """常驻 Chrome 里的 ChatGPT 没登录：重试没有意义，直接失败并在输出里标 code=not_logged_in。"""


class ChallengeError(RuntimeError):
    """chatgpt.com 停在 Cloudflare 人机验证页（"Just a moment..."）：不再重试 ChatGPT，同一个问题改问 gemini-browser。"""


GEMINI_QUERY = Path(__file__).resolve().parent.parent / "gemini-browser" / "query.py"
GEMINI_CDP_PORT = 9222   # Gemini 后备固定用 9222 浏览器（不跟 ChatGPT 端口走；用户 2026-12-05 指定）


def _ask_gemini_instead(question, port, max_wait, screenshot, reason, links=False):
    """ChatGPT 被人机验证挡住时，把同一个问题交给 gemini-browser/query.py（固定 GEMINI_CDP_PORT=9222，port 参数不再使用）。
    links=True 时用 Gemini 的 extract=text_links，链接同样按 Markdown [文字](地址) 保留。
    成功返回与 ChatGPT 相同结构的结果（多 "fallback": "gemini-browser"）；Gemini 也失败就抛出两边的真实错误，不产出替代内容。"""
    log(f"ChatGPT 被人机验证页挡住，改用 gemini-browser（CDP {GEMINI_CDP_PORT}）提问：{str(reason)[:160]}")
    payload = {"question": question, "cdp_port": GEMINI_CDP_PORT, "attempts": 3, "max_wait": max(600, int(max_wait)),
               "extract": "text_links" if links else "text"}
    if screenshot:
        payload["screenshot"] = screenshot
    try:
        proc = subprocess.run([sys.executable, str(GEMINI_QUERY), "-"], input=json.dumps(payload, ensure_ascii=False),
                              capture_output=True, text=True, timeout=payload["max_wait"] * 3 + 600)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ChatGPT 被人机验证挡住（{reason}），改用 Gemini 也超时")
    sys.stderr.write(proc.stderr)
    lines = [l for l in proc.stdout.strip().splitlines() if l.strip()]
    try:
        g = json.loads(lines[-1]) if lines else {}
    except Exception:
        g = {}
    if proc.returncode != 0 or not isinstance(g, dict) or not (g.get("answer") or "").strip():
        raise RuntimeError(f"ChatGPT 被人机验证挡住（{reason}）；改用 Gemini 也失败：{g.get('error') or proc.stdout[-300:] or 'exit=' + str(proc.returncode)}")
    result = {"answer": g["answer"], "question": question, "fallback": "gemini-browser"}
    for k in ("model", "screenshot"):
        if g.get(k):
            result[k] = g[k]
    log(f"Gemini 回答 {len(g['answer'])} 字符（fallback=gemini-browser）")
    return result


def json_error(msg, code=None):
    """输出 JSON 错误并退出"""
    out = {"error": msg}
    if code:
        out["code"] = code
    print(json.dumps(out, ensure_ascii=False), flush=True)
    sys.exit(1)


def log(msg):
    print(f"DEBUG {time.strftime('%H:%M:%S')}: {msg}", file=sys.stderr, flush=True)


def _debug_screenshot(page, prefix):
    # 截图统一写入本 Skill 的 tmp/（禁止写 /tmp/，避免被系统定期清理导致排障丢失）
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    path = str(TMP_DIR / f"{prefix}-{int(time.time() * 1000)}.png")
    try:
        page.screenshot(path=path, full_page=False, timeout=15000)
        log(f"screenshot saved: {path}")
    except Exception as exc:
        log(f"screenshot failed: {exc}")
    return path


def _norm(text):
    """只留字母、数字、汉字（核对输入框 / 提问气泡与提问是否一致用）。"""
    return re.sub(r"[\W_]+", "", text or "")


def _display_norm(text):
    """提问气泡的显示形态：ChatGPT 渲染时去掉 ``` 围栏行（连同语言名），其余文字照原样。"""
    return _norm(re.sub(r"^[ \t]*```[^\n]*$", "", text or "", flags=re.M))


def _conv_id(path):
    """本 tab 的对话 id：路径里 /c/ 后面的 UUID（如 /c/xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx）。"""
    m = re.search(r"/c/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", path or "", re.I)
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# tab 登记：信号中断时按 targetId 关；被强杀时留给下次运行补关
# ---------------------------------------------------------------------------

_ACTIVE_TABS = {}  # 本进程当前开着的 tab：targetId -> CDP 端口


def _cdp_http(port, path, timeout=5):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("GET", path)
        resp = c.getresponse()
        return resp.status, resp.read().decode("utf-8", "replace")
    finally:
        c.close()


def _reg_file(tid):
    return TAB_REG_DIR / f"{tid}.json"


def _register_tab(page, port):
    tid = page_owner_id(page)
    if not tid:
        log("新 tab 没拿到 targetId，无法登记（不影响查询）")
        return
    _ACTIVE_TABS[tid] = port
    try:
        TAB_REG_DIR.mkdir(parents=True, exist_ok=True)
        _reg_file(tid).write_text(json.dumps(
            {"pid": os.getpid(), "port": port, "target_id": tid, "created": int(time.time())}))
    except Exception as exc:
        log(f"登记 tab 失败（不影响查询）: {exc}")


def _unregister_tab(tid):
    _ACTIVE_TABS.pop(tid, None)
    try:
        _reg_file(tid).unlink(missing_ok=True)
    except Exception as exc:
        log(f"删除 tab 登记失败: {exc}")


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        return True  # 没权限等情况一律当它还活着，不动它的 tab


def _reap_orphan_tabs():
    """补关之前被强杀（kill -9 等）没来得及关的 tab：只认 tmp/tabs/ 里登记的、原进程已经不在的、
    仍开着且还停在 chatgpt.com / about:blank 的那个 targetId，别的 tab 一概不动。"""
    if not TAB_REG_DIR.is_dir():
        return
    for f in TAB_REG_DIR.glob("*.json"):
        try:
            info = json.loads(f.read_text())
            pid, port, tid = int(info["pid"]), int(info["port"]), str(info["target_id"])
        except Exception:
            if time.time() - f.stat().st_mtime > 86400:
                f.unlink(missing_ok=True)
            continue
        if pid == os.getpid() or _pid_alive(pid):
            continue
        try:
            _, body = _cdp_http(port, "/json/list")
            tabs = {t.get("id"): t for t in json.loads(body)}
        except Exception as exc:
            log(f"补关检查时读不到端口 {port} 的 tab 列表（下次再试）: {exc}")
            if time.time() - int(info.get("created") or 0) > 86400:
                f.unlink(missing_ok=True)
            continue
        tab = tabs.get(tid)
        if tab and re.match(r"^(https://chatgpt\.com/|about:blank)", tab.get("url") or ""):
            try:
                _cdp_http(port, f"/json/close/{tid}")
                log(f"补关上次没关掉的 tab {tid[:8]}（原进程 {pid} 已不在）")
            except Exception as exc:
                log(f"补关 tab {tid[:8]} 失败（下次再试）: {exc}")
                continue
        f.unlink(missing_ok=True)


def _on_signal(signum, frame):
    """被 SIGTERM / SIGHUP / Ctrl-C 打断：不经过 Playwright，直接按 targetId 走 CDP HTTP 关掉本进程的 tab，
    输出错误 JSON 后立即退出（此时 Playwright 可能正处在半截调用里，不能再指望它收尾）。"""
    for tid, port in list(_ACTIVE_TABS.items()):
        try:
            _cdp_http(port, f"/json/close/{tid}", timeout=3)
            _unregister_tab(tid)
        except Exception:
            pass
    try:
        name = signal.Signals(signum).name
    except Exception:
        name = str(signum)
    try:
        print(json.dumps({"error": f"被信号 {name} 中断，已关闭本进程的 tab"}, ensure_ascii=False), flush=True)
        log(f"收到 {name}，已关闭本进程的 tab，退出")
    except Exception:
        pass
    os._exit(1)


def _install_signal_handlers():
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except Exception:
            pass


def _close_tab(page):
    """只关本进程开的这个 tab（按 targetId），关掉了就删登记；没关掉就留登记，下次运行补关。"""
    if page is None:
        return
    tid = page_owner_id(page)
    if close_own_tab(page):
        log(f"已关闭本进程的 tab {tid[:8]}")
        if tid:
            _unregister_tab(tid)
    else:
        log(f"本进程的 tab {tid[:8]} 没关掉，登记留在 tmp/tabs/，下次运行时补关")
        _ACTIVE_TABS.pop(tid, None)


# ---------------------------------------------------------------------------
# 页面加载 / 输入框（沿用旧版实测有效的实现）
# ---------------------------------------------------------------------------

def _wait_textarea_editable(page, timeout_ms=150000):
    """等待 ChatGPT 输入框可见且可编辑。

    ChatGPT 输入框有两种形态：完全加载态是 div#prompt-textarea.ProseMirror
    （2026-10 起新版页面的 ProseMirror div 不再带 id=prompt-textarea，选择器同时匹配
    div.ProseMirror[contenteditable=true]）
    (contenteditable=true, 可见)；降级/loading 态并存一个隐藏的
    textarea[name=prompt-textarea] (display:none)。querySelector 按 DOM 顺序
    可能命中隐藏的 fallback，因此必须用 :visible 过滤并在 evaluate 中遍历
    候选选第一个可见且非 disabled 的元素。"""
    start = time.time()
    last_error = None
    selector_visible = '#prompt-textarea:visible, textarea[name="prompt-textarea"]:visible, div.ProseMirror[contenteditable="true"]:visible'
    challenge_seen_at = None

    while (time.time() - start) * 1000 < timeout_ms:
        try:
            state = _get_chatgpt_page_state(page)
            if _is_chatgpt_loading_or_challenge(state):
                if challenge_seen_at is None:
                    challenge_seen_at = time.time()
                elif time.time() - challenge_seen_at >= 90:   # 后台标签过 Cloudflare 验证实测 10～25 秒，30 秒会误判（2026-12-04 9225 实测 25 秒才过）；90 秒还没过就转 Gemini
                    raise ChallengeError(f"ChatGPT loading/challenge screen blocks composer: {state}")
            else:
                challenge_seen_at = None

            textarea = page.locator(selector_visible).first
            if textarea.count() > 0 and textarea.is_visible():
                editable = page.evaluate(
                    """
                    () => {
                      const candidates = document.querySelectorAll('#prompt-textarea, textarea[name="prompt-textarea"], div.ProseMirror[contenteditable="true"]');
                      for (const el of candidates) {
                        const cs = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        const disabled = (el.disabled === true) || el.hasAttribute('disabled');
                        const ariaDisabled = (el.getAttribute('aria-disabled') || '').toLowerCase() === 'true';
                        const visible = cs.display !== 'none' && cs.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                        if (visible && !disabled && !ariaDisabled) return true;
                      }
                      return false;
                    }
                    """
                )
                if editable:
                    return textarea
        except Exception as e:
            if isinstance(e, ChallengeError):
                raise
            last_error = str(e)

        time.sleep(1)

    state = _get_chatgpt_page_state(page)
    # 调用方 timeout（60s）比上面的 90 秒验证阈值短，阈值永远到不了 → 一直按普通超时重试、从不转 Gemini
    # （2026-12-05 dudetheftwars/wonderhop 停在 "Just a moment..." 重试 1 小时+）。超时时仍在验证页就按验证处理
    if _is_chatgpt_loading_or_challenge(state):
        raise ChallengeError(f"ChatGPT loading/challenge screen blocks composer for {timeout_ms}ms: {state}")
    raise TimeoutError(
        f"prompt input not editable within {timeout_ms}ms; "
        f"last_error={last_error}; page_state={state}"
    )


def _get_chatgpt_page_state(page):
    """Return compact page diagnostics for ChatGPT navigation failures."""
    try:
        return page.evaluate(
            """
            () => {
              const promptCount = document.querySelectorAll(
                '#prompt-textarea, textarea[name="prompt-textarea"], [contenteditable="true"]'
              ).length;
              const bodyText = (document.body && document.body.innerText || '').trim();
              return {
                url: location.href,
                title: document.title || '',
                readyState: document.readyState,
                bodyTextLength: bodyText.length,
                bodyTextPreview: bodyText.slice(0, 160),
                promptCount
              };
            }
            """
        )
    except Exception as exc:
        return {"error": str(exc)}


def _is_chatgpt_loading_or_challenge(state):
    title = (state.get("title") or "").strip().lower()
    body_len = int(state.get("bodyTextLength") or 0)
    prompt_count = int(state.get("promptCount") or 0)
    if prompt_count > 0:
        return False
    loading_titles = ("请稍候", "just a moment", "please wait", "checking your browser")
    return body_len == 0 and any(marker in title for marker in loading_titles)


def _dismiss_modal_beacon(page):
    try:
        page.evaluate(
            """
            () => {
              const selectors = [
                '#modal-beacon',
                '[data-testid="modal-beacon"]',
                '[data-state="open"].fixed.inset-0.z-50'
              ];
              for (const selector of selectors) {
                for (const el of document.querySelectorAll(selector)) {
                  el.remove();
                }
              }
            }
            """
        )
    except Exception:
        pass


def _get_prompt_text(page):
    # ChatGPT 有两个 #prompt-textarea：隐藏 fallback <textarea>(display:none) 在 DOM 前 +
    # 可见 ProseMirror <div>(contenteditable) 在后。裸 querySelector 返回第一个(隐藏 textarea，
    # innerText 永远为空)。必须优先选 contenteditable 的 ProseMirror div（2026-07-23 实测根因）。
    try:
        return page.evaluate("() => {" + _PICK_EDITOR_JS + r"""
          if (!el) return '';
          if (el.tagName === 'TEXTAREA' && 'value' in el) return el.value;
          return el.innerText || el.textContent || '';
        }""") or ""
    except Exception as exc:
        log(f"读输入框失败: {exc}")
        return ""


def _insert_in_chunks(page, text, chunk_size=5000):
    """分块 keyboard.insert_text：首块激活 ProseMirror model，再追加剩余块。

    单次 insert_text 超大文本（>10K 字符）时，CDP Input.dispatchKeyEvent 序列过长，
    ProseMirror model 更新极慢甚至落空（2026-07-23 实测：55K 字符单次 insert_text 后 45s 轮询内
    innerText 始终为 0）。分块输入让 model 增量更新，每块小、更新快。

    每块写完先等输入框里确实是"到目前为止的全部内容"，下一块之前把光标放回末尾：
    2026-11-22 实测 6275 字符分两块、块间只 sleep 0.8s 时，第二块开头 50 个字符被插到了全文末尾
    （ProseMirror 还在处理上一块，光标不在末尾）；改成等前缀 + 光标归位后，5.5 万字符 11 块逐字一致。
    某块之后前缀对不上就不再往下写，由调用方核对后清空重写。"""
    if not text:
        return
    if len(text) <= chunk_size:
        page.keyboard.insert_text(text)
        return
    for i in range(0, len(text), chunk_size):
        if i:
            try:
                page.evaluate("() => {" + _PICK_EDITOR_JS + r"""
                  if (!el) return;
                  el.focus();
                  const r = document.createRange();
                  r.selectNodeContents(el);
                  r.collapse(false);
                  const s = window.getSelection();
                  s.removeAllRanges();
                  s.addRange(r);
                }""")
            except Exception as exc:
                log(f"分块输入：光标移到末尾失败: {exc}")
        piece = text[i:i + chunk_size]
        page.keyboard.insert_text(piece)
        prefix = text[:i + len(piece)]
        wants = {_norm(prefix), _display_norm(prefix)}
        end = time.time() + 10 + len(piece) / 1000
        while _norm(_get_prompt_text(page)) not in wants:
            if time.time() > end:
                log(f"分块输入：第 {i // chunk_size + 1} 块写完后输入框内容与已写部分对不上，停止分块")
                return
            time.sleep(0.3)


def _goto_chatgpt(page, timeout_ms=60000):
    """导航到 chatgpt.com。chatgpt.com 是 SPA，在新 tab 导航时 domcontentloaded
    事件有时长时间不触发（页面实际会继续加载）。这里捕获 goto 超时后继续，
    由后续 _wait_textarea_editable 等待真实输入框就绪作为兜底。"""
    try:
        page.goto(CHATGPT_URL, wait_until="domcontentloaded", timeout=timeout_ms)
    except Exception as exc:
        log(f"goto chatgpt domcontentloaded 超时({exc})，由等待输入框兜底继续")
    # 主动等待页面脱离 loading 态（最多 90 秒）
    for _ in range(45):
        try:
            ready = page.evaluate("() => document.readyState")
            if ready and ready != "loading":
                break
        except Exception:
            pass
        time.sleep(2)

    # ChatGPT 可能停在空白的 "please wait" / "请稍候..." 页（document 已加载但没有输入框），这里识别并刷新
    last_state = None
    for attempt in range(1, 7):
        last_state = _get_chatgpt_page_state(page)
        if not _is_chatgpt_loading_or_challenge(last_state):
            return
        log(f"ChatGPT loading/challenge screen detected (attempt {attempt}/6): {last_state}")
        try:
            page.reload(wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            log(f"reload while waiting for ChatGPT failed: {exc}")
        time.sleep(10)

    raise ChallengeError(f"ChatGPT loading/challenge screen did not clear: {last_state}")


# ---------------------------------------------------------------------------
# 一次完整查询：开 tab → 输入 → 提交 → 等回答 → 读回答 → 关 tab
# ---------------------------------------------------------------------------

def _state(page):
    try:
        return page.evaluate(STATE_JS)
    except Exception as exc:
        return {"error": str(exc)}


def _brief(s):
    """日志 / 报错里用的页面状态摘要。"""
    keys = ("path", "users", "assistants", "len", "turnState", "asstCopy", "stop", "head", "error")
    return {k: s[k] for k in keys if s.get(k) not in (None, "", 0, False)}


def _scan_limit(page):
    """失败路径上看一眼页面有没有"消息太长"/"额度用完"的提示，有就转成 MessageTooLongError / UsageLimitError（不再重试）。"""
    try:
        t = page.evaluate(LIMIT_JS, {"hard": TOO_LONG_RE, "soft": "(?!)"})
    except Exception as exc:
        log(f"扫描消息过长提示失败: {exc}")
        t = {}
    if t.get("hits"):
        shot = _debug_screenshot(page, "chatgpt-message-too-long")
        raise MessageTooLongError(f"提问超过 ChatGPT 单条消息长度上限: {t['hits'][0]}; screenshot={shot}")
    try:
        r = page.evaluate(LIMIT_JS, {"hard": LIMIT_HARD_RE, "soft": LIMIT_SOFT_RE})
    except Exception as exc:
        log(f"扫描额度提示失败: {exc}")
        return
    for t in r.get("softs") or []:
        log(f"页面提示（降级模型，不算额度用完）: {t}")
    if r.get("hits"):
        shot = _debug_screenshot(page, "chatgpt-usage-limit")
        raise UsageLimitError(f"ChatGPT 账号额度已用完: {r['hits'][0]}; screenshot={shot}")


def _prepare_fresh(page):
    """等输入框可编辑，并确认是空白新对话（路径里没有 /c/、页面上没有任何消息）。返回输入框 locator。"""
    for round_ in (1, 2):
        composer = _wait_textarea_editable(page, timeout_ms=60000)
        s = _state(page)
        if s.get("error"):
            raise RuntimeError(f"读取页面状态失败: {s['error']}")
        if not ("/c/" in (s.get("path") or "") or s.get("users") or s.get("assistants")):
            return composer
        if round_ == 1:
            log(f"新 tab 不是空白新对话（{_brief(s)}），重新打开一次 chatgpt.com")
            _goto_chatgpt(page)
    shot = _debug_screenshot(page, "chatgpt-not-fresh")
    raise RuntimeError(f"拿到的不是空白新对话 tab（{_brief(s)}），换新 tab 重试; screenshot={shot}")


def _check_logged_in(page):
    """页面上有 Log in 按钮 = 没登录（未登录时 ChatGPT 也给输入框，但不是账号里的模型，回答不能用）。"""
    for i in range(2):
        try:
            if not page.evaluate(LOGIN_JS):
                return
        except Exception as exc:
            log(f"登录状态检查失败（跳过）: {exc}")
            return
        if i == 0:
            time.sleep(3)  # 会话刚加载时可能闪一下未登录界面，隔 3s 再看一次
    shot = _debug_screenshot(page, "chatgpt-not-logged-in")
    raise NotLoggedInError(f"ChatGPT 未登录（页面上有 Log in 按钮），需要人工登录; screenshot={shot}")


def _clear_composer(page, composer):
    """清空输入框（新 tab 里可能被 ChatGPT 恢复了草稿）。清干净返回 True。"""
    try:
        composer.focus()
        page.keyboard.press(SELECT_ALL)
        page.keyboard.press("Backspace")
    except Exception as exc:
        log(f"键盘清空输入框异常: {exc}")
    time.sleep(0.3)
    if _norm(_get_prompt_text(page)) == "":
        return True
    try:
        page.evaluate("() => {" + _PICK_EDITOR_JS + r"""
          if (!el) return;
          el.focus();
          if (el.tagName === 'TEXTAREA') { el.select(); }
          document.execCommand('selectAll', false, null);
          document.execCommand('delete', false, null);
        }""")
    except Exception as exc:
        log(f"execCommand 清空输入框异常: {exc}")
    time.sleep(0.3)
    return _norm(_get_prompt_text(page)) == ""


def _read_composer_until(page, wants, question):
    """写入后读输入框，长文本 ProseMirror 更新慢，对不上时再等一会儿。"""
    end = time.time() + 2 + len(question) / 10000
    while True:
        got = _norm(_get_prompt_text(page))
        if got in wants or time.time() > end:
            return got
        time.sleep(0.5)


def _fill_exact(page, composer, question, wants):
    """把提问写进本 tab 的输入框，写完逐字核对（只比字母数字汉字）必须和提问一致，否则清空重写。

    ProseMirror 只认真实键盘输入（fill / DOM 写入只改视觉 DOM，提交的是空内容，2026-06-27 实测），
    且要真实鼠标点一下输入框才接受键盘输入（2026-07-21 实测）；不需要带到前台（2026-11-26 实测）。"""
    # 不 bring_to_front：标签留在后台静默输入（Playwright 的焦点模拟让后台标签也收键盘输入，2026-11-26 实测）
    try:
        box = composer.bounding_box()
        if box:
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            time.sleep(0.5)
    except Exception as exc:
        log(f"点击输入框异常: {exc}")

    want_len = len(_norm(question))
    deadline = time.time() + 45
    rnd, got = 0, ""
    while True:
        rnd += 1
        if _clear_composer(page, composer):
            try:
                _insert_in_chunks(page, question)
            except Exception as exc:
                log(f"第 {rnd} 轮输入异常: {exc}")
            time.sleep(1 + len(question) / 20000)
            got = _read_composer_until(page, wants, question)
            if got in wants:
                log(f"输入成功并核对一致 (len={len(question)}, 第 {rnd} 轮)")
                return
            log(f"第 {rnd} 轮输入后内容不一致（输入框 {len(got)} / 提问 {want_len} 个字母数字），清空重写")
        else:
            log(f"第 {rnd} 轮：输入框清不干净（还剩 {len(_norm(_get_prompt_text(page)))} 个字母数字）")
        if time.time() > deadline:
            break
        time.sleep(2)
        try:
            composer.click(timeout=5000)
        except Exception:
            pass

    # 兜底 1：execCommand insertText（2026-07-19 实测能更新 ProseMirror model 并真正提交）
    log("键盘输入 45s 内没对上，改用 execCommand insertText")
    if _clear_composer(page, composer):
        try:
            page.evaluate("(text) => {" + _PICK_EDITOR_JS + r"""
              if (!el) return;
              el.focus();
              document.execCommand('insertText', false, text);
            }""", question)
        except Exception as exc:
            log(f"execCommand insertText 异常: {exc}")
        time.sleep(1 + len(question) / 20000)
        got = _read_composer_until(page, wants, question)
        if got in wants:
            log(f"execCommand insertText 成功并核对一致 (len={len(question)})")
            return
    # 兜底 2：只有真 textarea（降级形态）才用 fill；ProseMirror 上 fill 会提交空内容
    try:
        is_textarea = composer.evaluate("el => el.tagName === 'TEXTAREA'")
    except Exception:
        is_textarea = False
    if is_textarea:
        try:
            composer.fill(question, timeout=60000)
        except Exception as exc:
            log(f"textarea fill 异常: {exc}")
        got = _read_composer_until(page, wants, question)
        if got in wants:
            log(f"textarea fill 成功并核对一致 (len={len(question)})")
            return
    shot = _debug_screenshot(page, "chatgpt-fill-failed")
    raise RuntimeError(f"输入框写入失败（输入框 {len(got)} / 提问 {want_len} 个字母数字）; screenshot={shot}")


def _click_send(page):
    for sel in SEND_SELECTORS:
        loc = page.locator(sel)
        try:
            n = loc.count()
        except Exception:
            continue
        for i in range(n):
            btn = loc.nth(i)
            try:
                if btn.is_visible() and btn.is_enabled():
                    btn.click(timeout=10000)
                    return sel
            except Exception as exc:
                log(f"点发送按钮失败 ({sel}): {exc}")
    raise RuntimeError("找不到可点的发送按钮")


def _wait_sent(page, timeout):
    """等提交迹象：页面上出现提问 / 停止按钮 / 路径变成 /c/。"""
    end = time.time() + timeout
    while time.time() < end:
        s = _state(page)
        if not s.get("error") and (s.get("users") or s.get("stop") or "/c/" in (s.get("path") or "")):
            return s
        time.sleep(1)
    return None


def _submit(page, composer, question, wants):
    """点发送；20s 内没有任何提交迹象、且输入框里还是本次提问，才用 Enter 兜底一次
    （已经提交出去了就绝不再发，避免同一条发两次）。返回本 tab 的对话 id。"""
    _dismiss_modal_beacon(page)
    time.sleep(1)  # 给可能迟到的草稿恢复留出时间，下面再核对一次
    got = _norm(_get_prompt_text(page))
    if got not in wants:
        log(f"提交前核对：输入框内容变了（{len(got)} 个字母数字，可能被恢复的草稿覆盖），重新输入")
        _fill_exact(page, composer, question, wants)
        time.sleep(1)
        got = _norm(_get_prompt_text(page))
        if got not in wants:
            shot = _debug_screenshot(page, "chatgpt-composer-changed")
            raise RuntimeError(f"提交前输入框内容与提问不一致，放弃本 tab; screenshot={shot}")

    try:
        used = _click_send(page)
        log(f"已点发送 ({used})")
    except Exception as exc:
        log(f"点发送失败: {exc}")
    s = _wait_sent(page, 20)
    if s is None:
        got = _norm(_get_prompt_text(page))
        if got not in wants:
            shot = _debug_screenshot(page, "chatgpt-submit-failed")
            raise RuntimeError(f"提交未生效且输入框已不是本次提问（{len(got)} 个字母数字），不重发; screenshot={shot}")
        log("20s 内没有提交迹象，输入框仍是本次提问，按 Enter 兜底一次")
        try:
            composer.focus()
            page.keyboard.press("Enter")
        except Exception as exc:
            log(f"Enter 兜底异常: {exc}")
        s = _wait_sent(page, 20)
        if s is None:
            shot = _debug_screenshot(page, "chatgpt-submit-failed")
            raise RuntimeError(f"提交未生效: {_brief(_state(page))}; screenshot={shot}")

    end = time.time() + 60
    while time.time() < end:
        s = _state(page)
        conv = _conv_id(s.get("path"))
        if conv:
            log(f"提交成功: conversation={conv}")
            return conv
        time.sleep(1)
    shot = _debug_screenshot(page, "chatgpt-no-conversation-id")
    raise RuntimeError(f"已提交但 60s 内没拿到对话 id: {_brief(_state(page))}; screenshot={shot}")


def _strip_bubble(text, tail=True):
    text = re.sub(r"^\s*(You said:|你说[:：])\s*", "", text or "")
    if tail:
        text = re.sub(r"\s*(Show (more|less)|显示更多|显示更少|展开|收起)\s*$", "", text, flags=re.I)
    return text


def _bubble_matches(bubble, wants):
    lens = []
    variants = []
    for key in ("inner", "content"):
        for tail in (True, False):
            n = _norm(_strip_bubble(bubble.get(key), tail))
            if n in wants:
                return True, "exact"
            variants.append(n)
        lens.append(len(variants[-2]))
    # 容错：首尾各 30 个字母数字一致、长度相差不超过 10%（渲染时零星吞掉的个别字符）
    for n in variants:
        for w in wants:
            if n and w and n[:30] == w[:30] and n[-30:] == w[-30:] and 0.9 <= len(n) / len(w) <= 1.05:
                return True, "fuzzy"
    return False, f"气泡 {lens} / 提问 {sorted(len(w) for w in wants)} 个字母数字"


def _check_bubble(page, wants, timeout=30):
    """页面里恰好一条提问，且就是本进程发的那条。长提问在气泡里是折叠的：先点开这条提问的 Show more 再比。"""
    end = time.time() + timeout
    last, clicks = "", 0
    while True:
        try:
            bubbles = page.evaluate(BUBBLE_JS)
        except Exception as exc:
            bubbles, last = None, f"读取失败: {exc}"
        if bubbles is not None:
            if len(bubbles) > 1:
                shot = _debug_screenshot(page, "chatgpt-multi-question")
                raise RuntimeError(f"本 tab 里有 {len(bubbles)} 条提问，不是本进程的单条提问; screenshot={shot}")
            if len(bubbles) == 1:
                ok, how = _bubble_matches(bubbles[0], wants)
                if ok:
                    log(f"页面里的提问与本次提问一致（{how}{'，点开 Show more 后' if clicks else ''}）")
                    return
                folded = bool(bubbles[0].get("more"))
                last = how + ("，气泡仍是折叠的" if folded else "")
                if folded and clicks < 3:
                    clicks += 1
                    try:
                        res = page.evaluate(EXPAND_JS)
                    except Exception as exc:
                        res = f"点击失败: {exc}"
                    log(f"提问气泡是折叠的（{how}），点开这条提问的 Show more: {res}")
                    time.sleep(1.5)
                    continue  # 点开后马上重读（最多点 3 次，不会死循环）
            else:
                last = "页面上还没有提问气泡"
        if time.time() > end:
            break
        time.sleep(1)
    shot = _debug_screenshot(page, "chatgpt-question-mismatch")
    raise RuntimeError(f"页面里的提问不是本进程发的那条（{last}）; screenshot={shot}")


def _wait_response(page, conversation, max_wait):
    """完成判定：回答块下出现整条回答的 Copy 按钮（或本次等待里先见过 in_progress 的回合状态变成 complete）
    + 停止按钮连续两次不在 + 长度连续两次不变 + 回答区不是占位文字。
    回合状态在占位阶段（回答区只有 "ChatGPT"）就可能已经是 complete（2026-11-22 实测），没见过 in_progress 的不算数。
    停止按钮在（或回答区还是占位文字）但 600s 毫无变化、或停止按钮没了却 60s 没有完成标记，都判失败（交给上层开新 tab 重试）。"""
    start = time.time()
    prev_len, stable, last_change = -1, 0, start
    err_streak, started, next_log = 0, False, 0
    nostop, seen_progress = 0, False
    while True:
        elapsed = time.time() - start
        if elapsed > max_wait:
            shot = _debug_screenshot(page, "chatgpt-response-timeout")
            raise TimeoutError(f"等待回答超过 {max_wait}s: {_brief(_state(page))}; screenshot={shot}")
        time.sleep(2.5)
        if page.is_closed():
            raise RuntimeError("本进程的 tab 在等回答时被关掉了")
        s = _state(page)
        if s.get("error"):
            err_streak += 1
            log(f"读取回答状态异常 (连续 {err_streak} 次): {s['error']}")
            if err_streak >= 6:
                raise RuntimeError(f"连续 {err_streak} 次读不到本 tab 的页面状态（tab 被关 / 导航走 / 卡死）: {s['error']}")
            continue
        err_streak = 0
        if _conv_id(s.get("path")) != conversation:
            raise RuntimeError(f"本 tab 的对话变了（期望 {conversation}，实际 {s.get('path')}）")
        now = time.time()
        length = int(s.get("len") or 0)
        if length != prev_len:
            prev_len, stable, last_change = length, 0, now
        else:
            stable += 1
        nostop = 0 if s.get("stop") else nostop + 1
        if s.get("turnState") == "in_progress":
            seen_progress = True
        if not started:
            if s.get("stop") or s.get("assistants"):
                started = True
                log(f"已开始回答 ({int(elapsed)}s)")
            elif elapsed > 180:
                shot = _debug_screenshot(page, "chatgpt-no-response")
                raise RuntimeError(f"提交 180s 后仍没开始回答: {_brief(s)}; screenshot={shot}")
            else:
                continue
        placeholder = length <= 60 and bool(PLACEHOLDER_RE.fullmatch(s.get("head") or ""))
        done = s.get("asstCopy") or (seen_progress and s.get("turnState") == "complete")
        if done and not placeholder and nostop >= 2 and length > 0 and stable >= 2:
            log(f"回答完成 ({int(elapsed)}s, len={length}, copy={s.get('asstCopy')}, turn={s.get('turnState')!r})")
            return
        idle = now - last_change
        if s.get("stop") or placeholder:
            if idle > 600:
                shot = _debug_screenshot(page, "chatgpt-response-stalled")
                why = "停止按钮一直在" if s.get("stop") else "回答区一直只有占位文字"
                raise RuntimeError(f"回答 {int(idle)}s 没有任何变化（{why}）: {_brief(s)}; screenshot={shot}")
        elif idle > 60:
            shot = _debug_screenshot(page, "chatgpt-response-broken")
            raise RuntimeError(f"回答停止后 {int(idle)}s 没有完成标记（出错或被截断）: {_brief(s)}; screenshot={shot}")
        if now >= next_log:
            log(f"{int(elapsed)}s {_brief(s)} stable={stable}")
            next_log = now + 30


def _extract(page, wants, conversation, links=False):
    """只读本 tab：对话 id 没变、恰好一条提问且是本进程发的，才取回答。links=True 时回答里的链接按 Markdown 保留。"""
    try:
        page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    except Exception:
        pass
    s = _state(page)
    if _conv_id(s.get("path")) != conversation:
        raise RuntimeError(f"读回答前对话变了（期望 {conversation}，实际 {s.get('path')}）")
    _check_bubble(page, wants, timeout=5)
    a = page.evaluate(ANSWER_JS, bool(links))
    if a.get("users") != 1 or _conv_id(a.get("path")) != conversation:
        raise RuntimeError(f"读回答时本 tab 状态不对（提问 {a.get('users')} 条，路径 {a.get('path')}）")
    answer = "\n\n".join(t for t in (a.get("texts") or []) if t.strip()).strip()
    if not answer:
        raise RuntimeError("提取到的回答为空")
    if PLACEHOLDER_RE.fullmatch(answer):
        raise RuntimeError(f"提取到的只是占位文字，不是回答: {answer[:60]!r}")
    if len(answer) < 300 and LIMIT_ANSWER_RE.match(answer) and not re.search(LIMIT_SOFT_RE, answer, re.I):
        shot = _debug_screenshot(page, "chatgpt-usage-limit")
        raise UsageLimitError(f"ChatGPT 账号额度已用完: {answer[:200]}; screenshot={shot}")
    if len(answer) < 300 and ERROR_ANSWER_RE.match(answer):
        shot = _debug_screenshot(page, "chatgpt-answer-error")
        raise RuntimeError(f"ChatGPT 返回的是出错提示而不是回答: {answer[:200]}; screenshot={shot}")
    if links:
        linked = "\n\n".join(t for t in (a.get("linked") or []) if t.strip()).strip()
        if linked and not a.get("linkErr"):
            log(f"回答里的链接已按 Markdown [文字](地址) 保留: {a.get('links') or 0} 个")
            return linked
        log(f"保留链接失败，只取显示文字: {a.get('linkErr') or '带链接的回答为空'}")
    return answer


def _clear_draft(page):
    """提交前就失败、要关掉的 tab：先清空输入框再关。ChatGPT 会把没发出去的草稿恢复进下一个新开的
    chatgpt.com tab（别的进程的、用户自己的都会被恢复进去），不清就会串到别的 tab 里。"""
    try:
        if page is None or page.is_closed() or not _norm(_get_prompt_text(page)):
            return
        composer = page.locator('#prompt-textarea:visible, textarea[name="prompt-textarea"]:visible, '
                                'div.ProseMirror[contenteditable="true"]:visible').first
        if _clear_composer(page, composer):
            time.sleep(1.5)  # 等 ChatGPT 把清空后的草稿状态存下来再关
            log("提交前失败：已清空输入框里的草稿再关 tab")
        else:
            log("提交前失败：输入框里的草稿没清干净")
    except Exception as exc:
        log(f"清空草稿失败: {exc}")


def _answer_screenshot(page, path):
    """回答完成后、关 tab 之前给本 tab 截自查图（先把最后一条回答滚到视口顶部）。截不到只记日志，返回空串。"""
    try:
        p = Path(path).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        page.evaluate("() => {" + _JS_COMMON + r"""
          const a = assts[assts.length - 1];
          if (a) a.scrollIntoView({block: 'start'});
        }""")
        time.sleep(1)
        page.screenshot(path=str(p), full_page=False, timeout=15000)
        if p.stat().st_size > 0:
            log(f"自查截图已保存（本 tab，回答完成后）: {p}")
            return str(p)
        log(f"自查截图是空文件: {p}")
    except Exception as exc:
        log(f"自查截图失败（不影响回答）: {exc}")
    return ""


def _run_once(context, port, question, max_wait, screenshot=None, links=False):
    page, popups = None, []
    wants = {_norm(question), _display_norm(question)} - {""}
    try:
        with cdp_input_lock(port):
            page = open_new_tab(context, port=port)
            _register_tab(page, port)
            # 本 tab 自己弹出的新窗口也归本进程，结束时一起关
            page.on("popup", lambda p: popups.append(p))
            try:
                _goto_chatgpt(page)
                composer = _prepare_fresh(page)
                time.sleep(1.5)  # 新 tab 的草稿恢复在输入框就绪后才发生，等它落定再清空
                _check_logged_in(page)
                check_own_tab(context, page)
                _fill_exact(page, composer, question, wants)
                check_own_tab(context, page)
                conversation = _submit(page, composer, question, wants)
            except Exception:
                _clear_draft(page)  # 还在输入锁里清，不和别的进程抢输入
                raise
        # 提交后释放输入锁，下面只读本 tab
        _check_bubble(page, wants, timeout=30)
        _wait_response(page, conversation, max_wait)
        check_own_tab(context, page)
        answer = _extract(page, wants, conversation, links)
        log(f"完成: len={len(answer)} conversation={conversation}")
        result = {"answer": answer, "question": question, "conversation": conversation}
        if screenshot:
            shot = _answer_screenshot(page, screenshot)
            if shot:
                result["screenshot"] = shot
        return result
    except (UsageLimitError, NotLoggedInError, MessageTooLongError):
        raise
    except Exception:
        try:
            alive = page is not None and not page.is_closed()
        except Exception:
            alive = False
        if alive:
            _scan_limit(page)  # 页面上有额度用完的提示就改判 usage_limit（不重试）
        raise
    finally:
        # 只关本次打开的 tab（按 targetId）和它自己弹出的窗口，不动常驻 Chrome 里的其他页面
        for pop in popups:
            try:
                pop.close()
            except Exception as exc:
                log(f"关闭本 tab 弹出的窗口失败: {exc}")
        _close_tab(page)


def query_chatgpt(question, output_file=None, output_format="json", browser_profile=None, cdp_port=None,
                  attempts=3, max_wait=DEFAULT_MAX_WAIT, screenshot=None, links=False):
    """向 ChatGPT 提问并获取回答（CLI 入口）：连常驻 Chrome，每次尝试都开新 tab、用完就关，失败退避后重试。"""
    question = question.replace("\r\n", "\n").replace("\r", "\n")
    port = int(cdp_port) if cdp_port else get_cdp_port_from_profile(browser_profile)
    _install_signal_handlers()
    try:
        _reap_orphan_tabs()
    except Exception as exc:
        log(f"补关遗留 tab 时出错（忽略）: {exc}")
    playwright = None
    try:
        playwright, browser, context = connect_to_chrome(port=port)
        result, last_error = None, None
        for attempt in range(1, attempts + 1):
            log(f"第 {attempt}/{attempts} 次查询（端口 {port}，进程 {os.getpid()}，提问 {len(question)} 字符）")
            try:
                result = _run_once(context, port, question, max_wait, screenshot, links)
                break
            except (UsageLimitError, NotLoggedInError, MessageTooLongError) as exc:
                log(f"第 {attempt} 次失败（不重试）: {exc}")
                raise
            except ChallengeError as exc:
                log(f"第 {attempt} 次失败（人机验证，不再重试 ChatGPT）: {exc}")
                result = _ask_gemini_instead(question, port, max_wait, screenshot, exc, links)
                break
            except Exception as exc:
                last_error = exc
                log(f"第 {attempt} 次失败: {exc}")
                if attempt < attempts:
                    wait = min(60, 5 * 2 ** (attempt - 1))
                    log(f"{wait}s 后开新 tab 重试")
                    time.sleep(wait)
        if result is None:
            raise RuntimeError(f"{attempts} 次均失败: {last_error}")

        if output_file:
            path = Path(output_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            if output_format in ("markdown", "md", "raw"):
                path.write_text(result["answer"], encoding="utf-8")
            else:
                path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            result["output"] = str(path)
            log(f"已保存到 {path}")

        print(json.dumps(result, ensure_ascii=False), flush=True)
    except UsageLimitError as e:
        json_error(str(e), "usage_limit")
    except NotLoggedInError as e:
        json_error(str(e), "not_logged_in")
    except MessageTooLongError as e:
        json_error(str(e), "message_too_long")
    except Exception as e:
        log(f"异常 - {e}")
        traceback.print_exc(file=sys.stderr)
        json_error(str(e))
    finally:
        # 只断开 Playwright，不关常驻 Chrome
        if playwright:
            try:
                playwright.stop()
            except Exception:
                pass


if __name__ == "__main__":
    # 解析参数：支持 stdin（传 "-" 或无参数时从 stdin 读取）
    # 绕过 MAX_ARG_STRLEN 单参数 131072 字节上限：trends-daily-pipeline 后段时段
    # 累积 seen_keywords 后 additionalPrompt 可达 85K+，加 trendsData 总 prompt 128K+，
    # 作为命令行 argv 会触发 "Argument list too long"（2026-07-24 18点事故）
    raw = sys.argv[1] if len(sys.argv) >= 2 and sys.argv[1] != "-" else sys.stdin.read()
    if not raw.strip():
        json_error("question is required")
    try:
        data = json.loads(raw)
    except Exception:
        json_error("invalid JSON input")
    if not isinstance(data, dict):
        json_error("invalid JSON input")
    question = data.get("question") or ""
    if not isinstance(question, str) or not question.strip():
        json_error("question is required")
    try:
        attempts = int(data.get("attempts") or os.environ.get("CHATGPT_QUERY_ATTEMPTS") or 3)
        max_wait = int(data.get("max_wait") or DEFAULT_MAX_WAIT)
    except (TypeError, ValueError):
        json_error("attempts / max_wait 必须是整数")
    screenshot = data.get("screenshot") or None
    if screenshot is not None and not isinstance(screenshot, str):
        json_error("screenshot 必须是 PNG 文件路径字符串")
    links = data.get("links")
    if links is None:
        links = False
    elif not isinstance(links, bool):
        json_error("links 必须是 true 或 false")

    query_chatgpt(
        question,
        output_file=data.get("output") or None,
        output_format=data.get("format") or "json",
        browser_profile=data.get("browser_profile"),
        cdp_port=data.get("cdp_port"),
        attempts=max(1, attempts),
        max_wait=max(1, max_wait),
        screenshot=screenshot,
        links=links,
    )
