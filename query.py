#!/usr/bin/env python3
"""
ChatGPT Query Tool - 使用 Playwright
"""
import sys
import json
import time
import os
from pathlib import Path

# 添加 connect_cdp 路径
sys.path.insert(0, str(Path(__file__).parent))

try:
    from connect_cdp import connect_to_chrome, open_new_tab, get_cdp_port_from_profile
except ImportError:
    print(json.dumps({"error": "connect_cdp module not found"}))
    sys.exit(0)


def json_error(msg):
    """输出 JSON 错误并退出"""
    print(json.dumps({"error": msg}))
    sys.exit(1)


def _wait_textarea_editable(page, timeout_ms=150000):
    """等待 ChatGPT 输入框可见且可编辑。

    ChatGPT 输入框有两种形态：完全加载态是 div#prompt-textarea.ProseMirror
    (contenteditable=true, 可见)；降级/loading 态并存一个隐藏的
    textarea[name=prompt-textarea] (display:none)。querySelector 按 DOM 顺序
    可能命中隐藏的 fallback，因此必须用 :visible 过滤并在 evaluate 中遍历
    候选选第一个可见且非 disabled 的元素。"""
    start = time.time()
    last_error = None
    selector_visible = '#prompt-textarea:visible, textarea[name="prompt-textarea"]:visible'
    challenge_seen_at = None

    while (time.time() - start) * 1000 < timeout_ms:
        try:
            state = _get_chatgpt_page_state(page)
            if _is_chatgpt_loading_or_challenge(state):
                if challenge_seen_at is None:
                    challenge_seen_at = time.time()
                elif time.time() - challenge_seen_at >= 15:
                    raise RuntimeError(f"ChatGPT loading/challenge screen blocks composer: {state}")
            else:
                challenge_seen_at = None

            textarea = page.locator(selector_visible).first
            if textarea.count() > 0 and textarea.is_visible():
                editable = page.evaluate(
                    """
                    () => {
                      const candidates = document.querySelectorAll('#prompt-textarea, textarea[name="prompt-textarea"]');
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
            if isinstance(e, RuntimeError) and str(e).startswith("ChatGPT loading/challenge screen blocks composer"):
                raise
            last_error = str(e)

        time.sleep(1)

    state = _get_chatgpt_page_state(page)
    raise TimeoutError(
        f"prompt input not editable within {timeout_ms}ms; "
        f"last_error={last_error}; page_state={state}"
    )


def _is_locator_visible(page, selector):
    try:
        locator = page.locator(selector).first
        return locator.count() > 0 and locator.is_visible()
    except Exception:
        return False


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


def _is_chatgpt_loading_error(exc):
    text = str(exc)
    return (
        "ChatGPT loading/challenge screen" in text
        or "'title': '请稍候" in text
        or '"title": "请稍候' in text
    )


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
    # innerText 永远为空)。必须优先选 contenteditable 的 ProseMirror div，否则 insert_text 成功
    # 后这里仍读到空 → 误判输入失败 → 回退 fill → 提交空消息（2026-07-23 实测根因）。
    return page.evaluate(
        """() => {
          const all = document.querySelectorAll('#prompt-textarea, textarea[name="prompt-textarea"]');
          let el = null;
          for (const e of all) { if (e.isContentEditable) { el = e; break; } }
          if (!el) { for (const e of all) { if (e.offsetWidth > 0 && e.offsetHeight > 0) { el = e; break; } } }
          if (!el) el = all[0];
          if (!el) return '';
          if (el.tagName === 'TEXTAREA' && 'value' in el) return el.value;
          return el.innerText || el.textContent || '';
        }"""
    )


def _insert_in_chunks(page, text, chunk_size=5000):
    """分块 keyboard.insert_text：首块激活 ProseMirror model，再追加剩余块。

    单次 insert_text 超大文本（>10K 字符）时，CDP Input.dispatchKeyEvent 序列过长，
    ProseMirror model 更新极慢甚至落空，_get_prompt_text 长时间读到空（2026-07-23 实测：
    55K 字符单次 insert_text 后 45s 轮询内 innerText 始终为 0，但 attempt 间 DOM 已有内容）。
    分块输入让 model 增量更新，每块小、更新快、可被 _get_prompt_text 及时读到。"""
    if not text:
        return
    if len(text) <= chunk_size:
        page.keyboard.insert_text(text)
        return
    # 首块：激活 ProseMirror editor view（光标在末尾）
    page.keyboard.insert_text(text[:chunk_size])
    time.sleep(0.8)
    # 追加剩余块（不清空，光标保持在末尾，逐块追加）
    for i in range(chunk_size, len(text), chunk_size):
        page.keyboard.insert_text(text[i:i + chunk_size])
        time.sleep(0.3)


def _fill_prompt_robust(page, textarea, question):
    """可靠填入 ChatGPT contenteditable 输入框，兼容超长 prompt。

    ChatGPT 输入框是 ProseMirror contenteditable <div>。fill()/execCommand/DOM
    写入只改视觉 DOM，ProseMirror 内部 model 不更新，提交时发送空内容导致消息
    不进对话（2026-06-27 实测：fill 后 innerText 有值，点 send 仅短暂出现 stop
    按钮但主对话区 articles=0，消息未发送）。只有真实键盘事件 (keyboard.insert_text)
    能让 ProseMirror model 更新并真正提交。因此 contenteditable 一律优先真实键盘。"""
    # query.py 始终新建 tab，新 tab 在后台时 keyboard 事件无法激活 ProseMirror（insert_text
    # 落空、_get_prompt_text 读到空、最终 fill 发送空消息）。必须先把 page 带到前台，再用
    # 真实鼠标点击输入框中心建立焦点，ProseMirror editor 才会接受 keyboard 输入（2026-07-21 实测）。
    try:
        page.bring_to_front()
    except Exception:
        pass
    try:
        _box = textarea.bounding_box()
        if _box:
            page.mouse.click(_box["x"] + _box["width"] / 2, _box["y"] + _box["height"] / 2)
            time.sleep(0.5)
    except Exception:
        pass
    textarea.focus()
    textarea.click()

    # 检测是否 contenteditable（ProseMirror）。真实键盘是其 model 唯一认可的输入。
    try:
        is_contenteditable = textarea.evaluate(
            "el => el.isContentEditable === true || el.getAttribute('contenteditable') === 'true'"
        )
    except Exception:
        is_contenteditable = False

    if is_contenteditable:
        try:
            print("DEBUG: contenteditable(ProseMirror) 使用 keyboard.insert_text 输入", file=sys.stderr)
            textarea.focus()
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            time.sleep(0.5)
            _insert_in_chunks(page, question)
            time.sleep(1.5)
            input_text = _get_prompt_text(page)
            if input_text and len(input_text.strip()) > 0:
                print(f"DEBUG: insert_text(分块) 成功(len={len(input_text)})", file=sys.stderr)
                return input_text
            # ProseMirror editor view 在新 tab/页面切换后有挂载延迟，首次 insert_text 可能落空。
            # 真实键盘是 ProseMirror model 唯一认可的输入，重试 insert_text 比 fallback execCommand 更可靠
            # （2026-07-21 实测：页面稳定后 keyboard.insert_text 必成功，execCommand 反而读不到内容）。
            # ProseMirror editor view 在新 tab/页面切换后有挂载延迟（实测页面稳定后必能写入，
            # 但新 tab 刚 goto 完 ProseMirror 可能尚未就绪）。轮询等待最多 45s，每 ~3s 重新
            # 聚焦并尝试 insert_text，直到内容真正进入 ProseMirror model。真实键盘是其 model
            # 唯一认可的输入方式，比 fallback execCommand/fill 可靠（2026-07-21 实测）。
            _pm_deadline = time.time() + 45
            _pm_round = 0
            while time.time() < _pm_deadline:
                _pm_round += 1
                print(f"DEBUG: 等待 ProseMirror 就绪并重试 insert_text (轮 {_pm_round})", file=sys.stderr)
                textarea.focus()
                textarea.click()
                time.sleep(2)
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                time.sleep(0.3)
                _insert_in_chunks(page, question)
                time.sleep(1.5)
                input_text = _get_prompt_text(page)
                if input_text and len(input_text.strip()) > 0:
                    print(f"DEBUG: ProseMirror 就绪，insert_text(分块) 成功(len={len(input_text)}, 轮 {_pm_round})", file=sys.stderr)
                    return input_text
            print(f"DEBUG: 轮询 45s 后 ProseMirror 仍不可输入(len={len(input_text or '')})，尝试 execCommand insertText", file=sys.stderr)
            # 2026-07-19 新增 fallback：ChatGPT composer 变更后 keyboard.insert_text 对部分账号/长 prompt 失效，
            # 实测 document.execCommand('insertText') 能正确更新 ProseMirror model 并真正提交（短文本 Say OK 验证发送成功）。
            textarea.focus()
            page.evaluate(
                """(text) => {
                    const _a = document.querySelectorAll('#prompt-textarea, textarea[name="prompt-textarea"]'); let el = null; for (const _e of _a) { if (_e.isContentEditable) { el = _e; break; } } if (!el) { for (const _e of _a) { if (_e.offsetWidth > 0 && _e.offsetHeight > 0) { el = _e; break; } } } el = el || _a[0];
                    if (!el) return;
                    el.focus();
                    document.execCommand('selectAll', false, null);
                    document.execCommand('insertText', false, text);
                }""",
                question,
            )
            time.sleep(1)
            input_text = _get_prompt_text(page)
            if input_text and len(input_text.strip()) > 0:
                print(f"DEBUG: execCommand insertText 成功(len={len(input_text)})", file=sys.stderr)
                return input_text
            print(f"DEBUG: execCommand insertText 后输入框仍空(len={len(input_text or '')})，回退 fill", file=sys.stderr)
        except Exception as exc:
            print(f"DEBUG: contenteditable 输入异常，回退 fill: {exc}", file=sys.stderr)

    # 非 contenteditable（真 textarea）或 keyboard 回退：用 fill
    textarea.fill(question, timeout=120000)
    input_text = _get_prompt_text(page)
    if input_text and len(input_text.strip()) > 0:
        return input_text

    # DOM 兜底（对 ProseMirror 通常无效，仅真 textarea fill 失效时兜底）
    page.evaluate(
        """
        (text) => {
          const _a = document.querySelectorAll('#prompt-textarea, textarea[name="prompt-textarea"]'); let el = null; for (const _e of _a) { if (_e.isContentEditable) { el = _e; break; } } if (!el) { for (const _e of _a) { if (_e.offsetWidth > 0 && _e.offsetHeight > 0) { el = _e; break; } } } el = el || _a[0];
          if (!el) throw new Error('prompt textarea missing');
          el.focus();
          if ('value' in el) {
            el.value = text;
          } else {
            el.innerText = text;
            el.textContent = text;
          }
          el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: text}));
          el.dispatchEvent(new Event('change', {bubbles: true}));
        }
        """,
        question,
    )
    time.sleep(1)
    return _get_prompt_text(page)


def _debug_screenshot(page, prefix):
    path = f"/tmp/{prefix}-{int(time.time())}.png"
    try:
        page.screenshot(path=path, full_page=False)
        print(f"DEBUG: screenshot saved: {path}", file=sys.stderr)
    except Exception as exc:
        print(f"DEBUG: screenshot failed: {exc}", file=sys.stderr)
    return path


def _verify_prompt_submitted(page, before_user_count, timeout_sec=30):
    """确认 ChatGPT 已收到用户消息或进入生成态。"""
    stop_sel = 'button[data-testid="stop-button"], button[aria-label*="停止"], button[aria-label*="Stop"]'
    end = time.time() + timeout_sec
    last_state = None
    while time.time() < end:
        try:
            state = page.evaluate(
                """
                (stopSel) => {
                  const userCount = document.querySelectorAll('[data-message-author-role="user"]').length;
                  const assistantCount = document.querySelectorAll('[data-message-author-role="assistant"]').length;
                  const stopVisible = !!document.querySelector(stopSel);
                  const prompt = document.querySelector('#prompt-textarea, textarea[name="prompt-textarea"]');
                  const promptText = prompt ? ('value' in prompt ? prompt.value : (prompt.innerText || prompt.textContent || '')) : '';
                  return {userCount, assistantCount, stopVisible, promptTextLength: (promptText || '').trim().length};
                }
                """,
                stop_sel,
            )
            last_state = state
            if state.get("userCount", 0) > before_user_count or state.get("stopVisible") or state.get("assistantCount", 0) > 0:
                print(f"DEBUG: submit verified: {state}", file=sys.stderr)
                return state
        except Exception as exc:
            print(f"DEBUG: submit verify exception: {exc}", file=sys.stderr)
        time.sleep(1)
    screenshot = _debug_screenshot(page, "chatgpt-submit-not-verified")
    raise RuntimeError(f"submit not verified within {timeout_sec}s; state={last_state}; screenshot={screenshot}")


def _submit_prompt_robust(page, textarea, submit_button, before_user_count):
    """提交 prompt，并在点击不生效时使用键盘和 DOM 兜底。"""
    attempts = [
        ("click send button", lambda: submit_button.click(timeout=30000)),
        ("keyboard Enter", lambda: (textarea.focus(), page.keyboard.press("Enter"))),
        ("keyboard Control+Enter", lambda: (textarea.focus(), page.keyboard.press("Control+Enter"))),
        (
            "DOM click visible send",
            lambda: page.evaluate(
                """
                () => {
                  const selectors = 'button[data-testid="send-button"], button[aria-label*="发送"], button[aria-label*="Send"]';
                  const buttons = Array.from(document.querySelectorAll(selectors)).filter((btn) => {
                    const style = window.getComputedStyle(btn);
                    const rect = btn.getBoundingClientRect();
                    const ariaDisabled = (btn.getAttribute('aria-disabled') || '').toLowerCase() === 'true';
                    return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0 && !btn.disabled && !ariaDisabled;
                  });
                  const btn = buttons[buttons.length - 1] || buttons[0];
                  if (!btn) throw new Error('visible send button missing');
                  btn.click();
                  return true;
                }
                """
            ),
        ),
        (
            "form requestSubmit",
            lambda: page.evaluate(
                """
                () => {
                  const prompt = document.querySelector('#prompt-textarea, textarea[name="prompt-textarea"]');
                  const form = prompt ? prompt.closest('form') : null;
                  if (!form) throw new Error('prompt form missing');
                  if (form.requestSubmit) form.requestSubmit();
                  else form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
                  return true;
                }
                """
            ),
        ),
    ]

    last_error = None
    for label, action in attempts:
        print(f"DEBUG: 尝试提交: {label}", file=sys.stderr)
        _dismiss_modal_beacon(page)
        try:
            action()
        except Exception as exc:
            last_error = exc
            print(f"DEBUG: 提交尝试失败 ({label}): {exc}", file=sys.stderr)
            try:
                stop_visible = page.locator('button[data-testid="stop-button"], button[aria-label*="停止"], button[aria-label*="Stop"]').count() > 0
            except Exception:
                stop_visible = False
            if not stop_visible:
                continue

        try:
            return _verify_prompt_submitted(page, before_user_count, timeout_sec=20)
        except Exception as exc:
            last_error = exc
            print(f"DEBUG: 提交未验证 ({label}): {exc}", file=sys.stderr)

    raise RuntimeError(f"submit failed after fallbacks: {last_error}")


def _goto_chatgpt(page, timeout_ms=60000):
    """导航到 chatgpt.com。chatgpt.com 是 SPA，在新 tab 导航时 domcontentloaded
    事件有时长时间不触发（页面实际会继续加载）。这里捕获 goto 超时后继续，
    由后续 _wait_textarea_editable 等待真实输入框就绪作为兜底，避免导航事件
    超时直接判定整个查询失败。"""
    try:
        page.goto("https://chatgpt.com/", wait_until="domcontentloaded", timeout=timeout_ms)
    except Exception as exc:
        print(f"DEBUG: goto chatgpt domcontentloaded 超时({exc})，由等待输入框兜底继续", file=sys.stderr)
    # 主动等待页面脱离 loading 态（最多 90 秒）。chatgpt SPA 走代理时
    # domcontentloaded 可能长时间不触发，但 document.readyState 会在后台推进，
    # 这里轮询确保进入交互态后再交给 _wait_textarea_editable，避免在 loading
    # 态下空等输入框超时。
    for _ in range(45):
        try:
            ready = page.evaluate("() => document.readyState")
            if ready and ready != "loading":
                break
        except Exception:
            pass
        time.sleep(2)

    # ChatGPT can land on a blank "please wait" / "请稍候..." interstitial
    # whose document is technically loaded but has no composer. Detect it here
    # so callers get a clear page-state error instead of repeated textarea
    # timeouts.
    last_state = None
    for attempt in range(1, 7):
        last_state = _get_chatgpt_page_state(page)
        if not _is_chatgpt_loading_or_challenge(last_state):
            return
        print(
            f"DEBUG: ChatGPT loading/challenge screen detected "
            f"(attempt {attempt}/6): {last_state}",
            file=sys.stderr,
        )
        try:
            page.reload(wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            print(f"DEBUG: reload while waiting for ChatGPT failed: {exc}", file=sys.stderr)
        time.sleep(10)

    raise RuntimeError(f"ChatGPT loading/challenge screen did not clear: {last_state}")


def _execute_query(page, question, output_file=None, output_format="json"):
    """
    核心查询逻辑：在已有的 page 上执行 ChatGPT 查询。
    不管理 CDP 连接，由调用方负责连接/断开。
    错误通过 raise 抛出。

    Args:
        page: Playwright Page 对象
        question: 问题文本
        output_file: 输出文件路径（可选）
        output_format: 输出格式 (json/markdown/raw/md)

    Returns:
        dict: {"answer": ..., "question": ...}
    """
    # 3) 导航到 ChatGPT 新对话
    print("DEBUG: 打开 ChatGPT", file=sys.stderr)
    _goto_chatgpt(page)
    time.sleep(3)

    # 3.5) 确保进入新对话：若导航后页面仍在已有对话（存在 user 消息残留，
    #       常见于预检 Say OK 或上次查询未清理），点击侧栏 New chat 重置，
    #       防止新问题被追加到脏对话上下文导致返回异常短答（如预检后
    #       get-dev-info 返回 "OK" 2 字节的污染事故）。正常新对话
    #       ([data-message-author-role="user"] count==0) 时本块不执行，零影响。
    try:
        _dirty_user_count = page.locator('[data-message-author-role="user"]').count()
        if _dirty_user_count > 0:
            print(f"DEBUG: 检测到脏对话({_dirty_user_count}条user消息)，重置为新对话", file=sys.stderr)
            _new_chat = page.locator(
                'nav a[href="/"], a[aria-label*="New chat" i], a[aria-label*="新建对话"], '
                'button[aria-label*="New chat" i], button[aria-label*="新建对话"]'
            ).first
            try:
                _new_chat.wait_for(state="visible", timeout=3000)
                _new_chat.click()
                time.sleep(2)
                print("DEBUG: 已点击 New chat 重置为新对话", file=sys.stderr)
            except Exception:
                print("DEBUG: New chat 按钮不可用，兜底重新 goto 根 URL", file=sys.stderr)
                _goto_chatgpt(page)
                time.sleep(3)
    except Exception as e:
        print(f"DEBUG: 脏对话检测/重置异常({e})，继续后续流程", file=sys.stderr)

    # 4) 进入输入阶段前先清理遮挡；真正的等待交给后面的重试逻辑
    print("DEBUG: 等待输入框", file=sys.stderr)
    _dismiss_modal_beacon(page)

    # 5) 聚焦、输入并提交（提交链路失败时整页重试一次）
    print(f"DEBUG: 输入问题 (长度={len(question)})", file=sys.stderr)
    last_submit_error = None

    for submit_chain_attempt in range(1, 3):
        last_fill_error = None
        textarea = None

        for attempt in range(1, 4):
            try:
                _dismiss_modal_beacon(page)
                textarea = _wait_textarea_editable(page, timeout_ms=60000)
                input_text = _fill_prompt_robust(page, textarea, question)
                print(f"DEBUG: 输入框内容 (长度={len(input_text)})", file=sys.stderr)

                if not input_text or len(input_text.strip()) == 0:
                    raise RuntimeError("input is empty after robust fill")

                break
            except Exception as e:
                last_fill_error = e
                print(f"DEBUG: 第 {attempt}/3 次 fill 失败: {e}", file=sys.stderr)
                if attempt >= 3:
                    raise
                print("DEBUG: 重载 ChatGPT 页面后重试 fill", file=sys.stderr)
                _goto_chatgpt(page)
                time.sleep(3)
                _dismiss_modal_beacon(page)
                _wait_textarea_editable(page, timeout_ms=60000)

        if textarea is None:
            raise RuntimeError(f"fill failed: {last_fill_error}")

        try:
            print("DEBUG: 查找提交按钮", file=sys.stderr)
            before_user_count = page.locator('[data-message-author-role="user"]').count()
            submit_button = page.locator('button[data-testid="send-button"], button[aria-label*="发送"], button[aria-label*="Send"]').first
            if not submit_button.is_visible():
                _debug_screenshot(page, "chatgpt-submit-button-missing")
                raise RuntimeError("submit button not found")

            print(f"DEBUG: 提交问题 (链路尝试 {submit_chain_attempt}/2)", file=sys.stderr)
            _submit_prompt_robust(page, textarea, submit_button, before_user_count)
            last_submit_error = None
            break
        except Exception as e:
            last_submit_error = e
            print(f"DEBUG: 第 {submit_chain_attempt}/2 次提交链路失败: {e}", file=sys.stderr)
            if submit_chain_attempt >= 2:
                raise
            print("DEBUG: 重载 ChatGPT 页面后重试整条提交链路", file=sys.stderr)
            _goto_chatgpt(page)
            time.sleep(3)
            _dismiss_modal_beacon(page)

    if last_submit_error is not None:
        raise RuntimeError(f"submit flow failed: {last_submit_error}")

    # 7) 等待回答完成
    print("DEBUG: 等待回答完成", file=sys.stderr)

    STOP_SEL = 'button[data-testid="stop-button"], button[aria-label*="停止"], button[aria-label*="Stop"]'

    print("DEBUG: 等待开始生成", file=sys.stderr)
    for i in range(90):  # 最多等待15分钟
        time.sleep(10)
        try:
            if page.locator(STOP_SEL).count() > 0:
                print("DEBUG: 已开始生成", file=sys.stderr)
                break
            has_reply = page.evaluate("""
                () => {
                  const msgs = document.querySelectorAll('[data-message-author-role="assistant"]');
                  if (msgs.length === 0) return false;
                  const text = (msgs[msgs.length-1].textContent || '').trim();
                  if (text.length === 0) return false;
                  // 新版 ChatGPT reasoning(思考)阶段, assistant 容器先渲染占位文字("正在思考"/"Thinking"
                  // 等). 此时若 stop 按钮未被 STOP_SEL 匹配(新版 reasoning 控件选择器变化), has_reply 会
                  // 误判"短回答完成"提前 break, 最终提取到占位文字(amyhunt.wiki classify 3 次都拿到
                  // "正在思考"而非分类JSON 的根因). 排除 reasoning 占位, 让循环继续等到真正正文出现.
                  const ph = ['正在思考','正在生成','思考中','生成中','thinking','reasoning','思考'];
                  const lower = text.toLowerCase();
                  for (const p of ph) {
                    if (lower === p || lower === p + '...' || lower === p + '…' || lower.startsWith(p)) return false;
                  }
                  return true;
                }
            """)
            if has_reply:
                print("DEBUG: 回答已完成（短回答）", file=sys.stderr)
                break
        except:
            pass

    # 等待回答真正完成
    prev_text_len = 0
    stable_count = 0
    STABLE_REQUIRED = 3
    eval_error_streak = 0  # 连续 evaluate 异常计数: tab 被关闭/导航走(端口冲突)时 fail-fast

    for attempt in range(480):  # 最多等待40分钟
        time.sleep(5)

        try:
            has_stop = _is_locator_visible(page, STOP_SEL)
            has_streaming = page.evaluate(
                "!!document.querySelector('[class*=\"streaming\"]')"
            )

            text_lens = page.evaluate("""
                () => {
                  const msgs = document.querySelectorAll('[data-message-author-role="assistant"]');
                  let assistant = 0;
                  for (const m of msgs) assistant += (m.textContent||"").length;
                  // 取最后一条 assistant 消息文本头部, 用于降级判定区分"真实正文"与"reasoning 占位文字"("正在思考"等)
                  let assistantHead = "";
                  if (msgs.length > 0) assistantHead = (msgs[msgs.length-1].textContent||"").trim().slice(0, 80);
                  // 新版 ChatGPT (2026-07): 回复正文渲染在 div.contents 容器, 无 data-message-author-role
                  // 标记, 也无 article / [class*="markdown"] 结构. 取所有 div.contents 中最长 innerText
                  // 作为真实回复长度 (空容器/侧栏短片段自动排除). 这是新版下可靠度量回复长度的途径.
                  let contentsMax = 0;
                  for (const c of document.querySelectorAll("div.contents")) {
                    const t = (c.innerText || "").trim().length;
                    if (t > contentsMax) contentsMax = t;
                  }
                  let fallback = 0;
                  if (assistant === 0 && contentsMax === 0) {
                    // 最后兜底: main 区域 innerText 长度 (含用户问题回显, 仅用于稳定性判断,
                    // 不可单独用于"回答完成"判定 —— 需配合 has_copy_reply 保护)
                    const main = document.querySelector("main") || document.body;
                    fallback = (main.innerText || "").length;
                  }
                  return {assistant: assistant, contentsMax: contentsMax, fallback: fallback, assistantHead: assistantHead};
                }
            """)
            if isinstance(text_lens, dict):
                assistant_len = text_lens.get("assistant", 0)
                contents_len = text_lens.get("contentsMax", 0)
                assistant_head = text_lens.get("assistantHead", "")
                # cur_text_len (真实回复长度): 优先 assistant, 其次 div.contents, 最后 main 兜底
                cur_text_len = assistant_len if assistant_len > 0 else (contents_len if contents_len > 0 else text_lens.get("fallback", 0))
            else:
                assistant_len = 0
                cur_text_len = 0
                assistant_head = ""

            has_copy_reply = page.evaluate("""
                () => {
                  const btns = document.querySelectorAll('button[aria-label*="复制"], button[aria-label*="Copy"]');
                  return Array.from(btns).some(b =>
                    (b.ariaLabel || '').includes('复制回复') || (b.ariaLabel || '').includes('复制消息') || (b.ariaLabel || '').includes('Copy reply')
                  );
                }
            """)

        except Exception as e:
            eval_error_streak += 1
            print(f"DEBUG: 检查状态异常(streak={eval_error_streak}): {e}", file=sys.stderr)
            # 连续 ~30s(6×5s) page 读取失败 = chatgpt tab 被关闭/导航走(端口冲突时其他任务覆盖).
            # 此时 cur_text_len 永远为 0, 下方 stable_count 与死循环保护(stable_count>=30)均无法触达,
            # 旧逻辑会 dry-loop 直到 40min 总超时(实测 9227 被 website-create 父任务抢占时 classify 卡 5min+).
            # 正常偶发网络抖动不会连续 6 次失败, 不会误触.
            if eval_error_streak >= 6:
                raise RuntimeError(f"page 连续 {eval_error_streak*5}s 读取失败(疑似 chatgpt tab 被关闭/导航走/端口冲突), 建议换 CDP 端口重试: {e}")
            time.sleep(5)
            continue

        eval_error_streak = 0  # 读取成功, 重置连续异常计数

        if cur_text_len == prev_text_len and cur_text_len > 0:
            stable_count += 1
        else:
            stable_count = 0
        prev_text_len = cur_text_len

        # 完成判定: has_copy_reply(复制按钮出现=回复已存在) + 文本稳定 + 真实 assistant 消息长度>0
        # 关键: 必须用 assistant_len>0 (真实 data-message-author-role="assistant" 消息), 不能用 cur_text_len.
        # 原因: effort=极高 + 复杂prompt 触发 ChatGPT web search 时, 搜索框/搜索结果摘要会渲染进 div.contents
        # 导致 contents_len>0 且稳定, has_copy_reply 也可能误中 → 旧逻辑(cur_text_len>0)会提前判定完成,
        # 提取出搜索内容/问题回显 (assistant_len=0 的垃圾产物). 实测新版 ChatGPT 回复仍带
        # data-message-author-role="assistant" 标记, 故 assistant_len>0 是区分"真实回答"vs"搜索内容"的可靠信号.
        # reasoning 占位公共判定: assistant 仅"正在思考/Thinking"等占位时, 即使 has_copy_reply + 文本稳定,
        # 也绝不能判完成 —— 否则 ~20s 提前抢答占位文字. 主完成条件(下)与降级条件(not has_stop)共用此判定.
        # 2026-08-04 trends A2 曾因主完成条件缺此排除, 5 轮全部 ~20s 抢答"正在思考"(assistant_len=4) → 0 有效候选.
        _ph = ['正在思考','正在生成','思考中','生成中','thinking','reasoning','思考']
        _lower_head = (assistant_head or "").lower()
        _is_reasoning = any(_lower_head == p or _lower_head == p + '...' or _lower_head == p + '…' or _lower_head.startswith(p) for p in _ph)

        if has_copy_reply and stable_count >= STABLE_REQUIRED and assistant_len > 0 and not _is_reasoning:
            print(f"DEBUG: 回答完成 (等待了 {(attempt+1)*5} 秒, assistant_len={assistant_len}, cur_text_len={cur_text_len}, stop_visible={has_stop}, stream={has_streaming})", file=sys.stderr)
            break

        # 降级完成判定 (无复制按钮场景): stop 按钮消失(生成结束) + 文本稳定30s + 真实 assistant 消息长度>0
        # 不依赖 has_streaming: [class*="streaming"] 会匹配 CSS streaming-animation 动画类, 始终为 True 不可靠
        if not has_stop and stable_count >= 6:
            # _is_reasoning 已在上方主完成条件前计算 (公共判定), 此处复用.
            if assistant_len > 0 and not _is_reasoning:
                print(f"DEBUG: 回答完成-降级判断 (等待了 {(attempt+1)*5} 秒, assistant_len={assistant_len}, cur_text_len={cur_text_len})", file=sys.stderr)
                break
            elif assistant_len > 0 and _is_reasoning:
                # assistant 仅 reasoning 占位, stop 不可见, 不 break 也不报错, 继续等真正正文
                print(f"DEBUG: 降级命中但 assistant 仅为 reasoning 占位(head={assistant_head!r}), 继续等待真正正文...", file=sys.stderr)
            else:
                # stop 消失 + 文本稳定30s + 仍无真实 assistant 消息 (assistant_len=0)
                # → 搜索/reasoning 已结束但未输出回答正文 (仅有 div.contents 搜索内容/问题回显, 非真实回答), 判定失败
                print(f"DEBUG: 搜索/reasoning 结束但无真实 assistant 回复(等待了 {(attempt+1)*5} 秒, cur_text_len={cur_text_len}), 判定未输出回答", file=sys.stderr)
                raise RuntimeError("ChatGPT 搜索/reasoning 完成但未输出真实 assistant 回复(stop 消失 30s 后仍无 data-message-author-role=assistant 消息)")

        # 死循环硬保护: 文本长时间停滞(stable_count>=30 ≈ 150s 无变化) 且无 copy_reply
        # → ChatGPT 卡在 web search/reasoning 死循环(stop 始终在, 持续 search 不产出回复),
        #   line 678(需 has_copy_reply) 和 line 684(需 not has_stop) 都不满足, stable 持续累加.
        #   提前失败让上层换 CDP 端口/回退, 而非干等 40min 总超时.
        # 实测: Void Hunters 新游戏 get-dev-info 在 9227 卡到 stable=44(220s) 仍未触发完成判定,
        #       手动 kill 才避免 40min 浪费. 正常回复持续增长会重置 stable_count, 不会误触本保护.
        # reasoning 占位长时间停滞也判死循环 (_is_reasoning 卡 150s 无进展 → 换 CDP 端口, 不干等 40min)
        if stable_count >= 30 and (not has_copy_reply or _is_reasoning):
            print(f"DEBUG: 回复停滞 {stable_count*5}s 无完成信号(copy_reply={has_copy_reply}, stop={has_stop}, assistant_len={assistant_len}), 判定 ChatGPT 死循环", file=sys.stderr)
            raise RuntimeError(f"ChatGPT 回复停滞 {stable_count*5}s 无完成信号(疑似 web search/reasoning 死循环, stop={has_stop}), 建议换 CDP 端口重试")

        if (attempt + 1) % 12 == 0:
            print(f"DEBUG: 仍在等待 ({(attempt+1)*5}s) stop_visible={has_stop} stream={has_streaming} len={cur_text_len} stable={stable_count} copy_reply={has_copy_reply}", file=sys.stderr)

    else:
        raise TimeoutError("timeout waiting for response (40min)")

    # 滚动到页面最底部
    print("DEBUG: 滚动到页面最底部", file=sys.stderr)
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    time.sleep(2)

    # 8) 提取回答
    print("DEBUG: 提取回答", file=sys.stderr)

    response = None

    try:
        response = page.evaluate("""
            () => {
              // 1. 优先: data-message-author-role=assistant (旧版/部分版本仍有效)
              const msgs = document.querySelectorAll('[data-message-author-role="assistant"]');
              const parts = [];
              for (const m of msgs) {
                const t = (m.innerText || "").trim();
                if (t) parts.push(t);
              }
              if (parts.length) return {text: parts.join("\\n\\n"), src: "assistant"};
              // 2. 新版 ChatGPT (2026-07): 回复正文渲染在 div.contents, 无 author-role/article/markdown.
              //    取所有 div.contents 中最长 innerText 作为回复正文 (空容器/侧栏短片段自动排除).
              //    命中时无需回显检测 (div.contents 不含用户问题 prompt).
              let best = "";
              for (const c of document.querySelectorAll("div.contents")) {
                const t = (c.innerText || "").trim();
                if (t.length > best.length) best = t;
              }
              if (best.length > 50) return {text: best, src: "div.contents"};
              // 3. 旧版兼容选择器
              const sels = [
                'article [class*="markdown"]',
                '[class*="thread"] [class*="message-content"]',
                'div[class*="markdown"]:not([contenteditable])',
                '[class*="message"] [class*="markdown"]'
              ];
              for (const sel of sels) {
                const els = document.querySelectorAll(sel);
                const texts = Array.from(els).map(e => (e.innerText||"").trim()).filter(t => t.length > 50);
                if (texts.length) return {text: texts.join("\\n\\n"), src: "fallback-sel"};
              }
              // 4. 最终兜底: main 区域 innerText (含侧边栏/问题回显噪声, 仅最后手段)
              const main = document.querySelector("main");
              const t = main ? main.innerText : (document.body.innerText || "");
              return {text: t, src: "main"};
            }
        """)
        if response and isinstance(response, dict):
            response_text = response.get("text", "") or ""
            src = response.get("src", "?")
            if response_text.strip():
                response = response_text
                print(f"DEBUG: 提取回答文本 [src={src}]，长度={len(response)}", file=sys.stderr)
            else:
                raise RuntimeError("提取文本为空")
        else:
            raise RuntimeError("evaluate 未返回文本")
    except Exception as e:
        raise RuntimeError(f"response not found: {e}")

    # 回显检测: 仅当提取源是 main 兜底时才有意义 (其他源不含用户问题 prompt).
    # main 兜底可能抓到问题回显 (reasoning 卡住不输出), 此时判定失败避免污染下游
    # (符合 CLAUDE.md ChatGPT 查询失败处理规则: 不把假数据当下游输入)
    if response and src == "main":
        q_norm = (question or "").strip()
        if q_norm and len(q_norm) > 50:
            q_probe = q_norm[:80]
            if q_probe and q_probe in response:
                print(f"DEBUG: main 兜底文本疑似问题回显(含用户问题开头{len(q_probe)}字符), 判定未生成回答", file=sys.stderr)
                raise RuntimeError("ChatGPT 未生成回答正文(main 兜底抓到问题回显, 可能 reasoning 卡住不输出)")

    print(f"DEBUG: 回答长度={len(response)}", file=sys.stderr)

    # 9) 处理输出
    result = {
        "answer": response,
        "question": question
    }

    if output_file:
        output_path = Path(output_file)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        if output_format in ("markdown", "md"):
            output_path.write_text(response, encoding='utf-8')
        elif output_format == "raw":
            output_path.write_text(response, encoding='utf-8')
        elif output_format == "json":
            output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')

        result["output"] = str(output_path)
        print(f"DEBUG: 已保存到 {output_path}", file=sys.stderr)

    return result


def query_chatgpt(question, output_file=None, output_format="json", browser_profile=None, cdp_port=None):
    """
    向 ChatGPT 提问并获取回答（CLI 入口，管理连接 + 调用 _execute_query）

    Args:
        question: 问题文本
        output_file: 输出文件路径（可选）
        output_format: 输出格式 (json/markdown/raw)
        browser_profile: 浏览器 profile 名称（可选）
        cdp_port: CDP 端口号（可选；指定时直连该端口，优先于 browser_profile）
    """
    playwright = None

    try:
        # 1) 连接到 Chrome
        print("DEBUG: 连接到 Chrome", file=sys.stderr)
        if cdp_port:
            print(f"DEBUG: 直连 CDP 端口: {cdp_port}", file=sys.stderr)
        elif browser_profile:
            print(f"DEBUG: 使用 browser profile: {browser_profile}", file=sys.stderr)
        playwright, browser, context = connect_to_chrome(port=cdp_port, profile_name=browser_profile)

        # 2) 始终创建新 tab（避免复用旧页面导致 ChatGPT 上下文污染）。
        # ChatGPT occasionally lands on a blank "请稍候..." interstitial where
        # reloads do not recover the composer. Retry only that class of failure
        # with a fresh tab so normal script errors still surface immediately.
        tab_port = cdp_port or (get_cdp_port_from_profile(browser_profile) if browser_profile else None)
        max_attempts = max(1, int(os.environ.get("CHATGPT_QUERY_ATTEMPTS", "3")))
        result = None
        last_error = None
        for query_attempt in range(1, max_attempts + 1):
            print(f"DEBUG: 创建新 tab (query attempt {query_attempt}/{max_attempts})", file=sys.stderr)
            page = open_new_tab(context, port=tab_port)

            try:
                # 3-9) 执行查询
                result = _execute_query(page, question, output_file, output_format)
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                if not _is_chatgpt_loading_error(exc) or query_attempt >= max_attempts:
                    raise
                print(
                    f"DEBUG: ChatGPT loading/challenge on query attempt "
                    f"{query_attempt}/{max_attempts}; retrying with fresh tab: {exc}",
                    file=sys.stderr,
                )
                try:
                    page.close()
                except Exception:
                    pass
                time.sleep(8)

        if result is None:
            raise RuntimeError(f"query failed without result: {last_error}")

        # 10) 断开 Playwright 连接
        print("DEBUG: 断开浏览器连接（保留标签页）", file=sys.stderr)
        try:
            playwright.stop()
        except:
            pass

        # 11) 输出结果到 stdout
        print(json.dumps(result, ensure_ascii=False))

    except Exception as e:
        print(f"DEBUG: 异常 - {e}", file=sys.stderr)
        import traceback
        traceback.print_exc(file=sys.stderr)
        json_error(str(e))

    finally:
        pass


if __name__ == "__main__":
    # 解析参数：支持 stdin（传 "-" 或无参数时从 stdin 读取）
    # 绕过 MAX_ARG_STRLEN 单参数 131072 字节上限：trends-daily-pipeline 后段时段
    # 累积 seen_keywords 后 additionalPrompt 可达 85K+，加 trendsData 总 prompt 128K+，
    # 作为命令行 argv 会触发 "Argument list too long"（2026-07-24 18点事故）
    if len(sys.argv) >= 2 and sys.argv[1] != "-":
        input_json = sys.argv[1]
    else:
        input_json = sys.stdin.read()
    if not input_json.strip():
        json_error("question is required")
    try:
        data = json.loads(input_json)
        question = data.get("question", "")
        output_file = data.get("output", "")
        output_format = data.get("format", "json")
        browser_profile = data.get("browser_profile", None)
        cdp_port = data.get("cdp_port", None)
    except:
        json_error("invalid JSON input")

    if not question:
        json_error("question is required")

    query_chatgpt(question, output_file if output_file else None, output_format, browser_profile, cdp_port)
