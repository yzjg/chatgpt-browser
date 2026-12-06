#!/usr/bin/env python3
"""
CDP 连接实现
"""
import sys
import http.client
import json
import time
import os
from pathlib import Path
from urllib.parse import quote
import os
import sys
import subprocess
import platform




def load_openclaw_config():
    """
    加载 OpenClaw 配置文件
    """
    config_path = Path.home() / ".openclaw" / "openclaw.json"
    if not config_path.exists():
        return None

    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print(f"警告: 无法加载配置文件: {e}", file=sys.stderr)
        return None


def get_cdp_port_from_profile(profile_name=None):
    """
    从 OpenClaw 配置中获取指定 profile 的 CDP 端口

    Args:
        profile_name: profile 名称，如果为 None 则使用默认 profile

    Returns:
        CDP 端口号
    """
    # DISPLAY 映射配置
    PROFILE_CONFIG = {
        'chrome-with-login': {
            'cdp_port': 9222,
            'display': ':11',
            'vnc_port': 5911
        },
        'xuqu-browser': {
            'cdp_port': 9223,
            'display': ':12',
            'vnc_port': 5912
        },
        'code-browser': {
            'cdp_port': 9224,
            'display': ':13',
            'vnc_port': 5913
        },
        'code-browser-2': {
            'cdp_port': 9225,
            'display': ':14',
            'vnc_port': 5914
        },
        'code-browser-3': {
            'cdp_port': 9226,
            'display': ':15',
            'vnc_port': 5915
        },
        'code-browser-4': {
            'cdp_port': 9227,
            'display': ':16',
            'vnc_port': 5916
        },
    }

    # 优先使用环境变量
    if os.environ.get('OPENCLAW_BROWSER_PROFILE'):
        profile_name = os.environ.get('OPENCLAW_BROWSER_PROFILE')

    # 如果指定了 profile，从映射表获取配置
    if profile_name and profile_name in PROFILE_CONFIG:
        config = PROFILE_CONFIG[profile_name]
        # 设置 DISPLAY 环境变量（如果需要）
        if 'display' in config:
            os.environ['DISPLAY'] = config['display']
        return config['cdp_port']

    config = load_openclaw_config()
    if not config:
        return 9222  # 默认端口

    browser_config = config.get('browser', {})
    profiles = browser_config.get('profiles', {})

    # 如果未指定 profile，使用默认 profile
    if not profile_name:
        profile_name = browser_config.get('defaultProfile', 'chrome-with-login')

    # 获取 profile 配置
    profile = profiles.get(profile_name)
    if not profile:
        print(f"警告: 未找到 profile '{profile_name}'，使用默认端口 9222", file=sys.stderr)
        return 9222

    # 从 cdpUrl 中提取端口
    cdp_url = profile.get('cdpUrl', 'http://127.0.0.1:9222')
    try:
        # 解析 URL 获取端口
        if ':' in cdp_url:
            port_str = cdp_url.split(':')[-1].rstrip('/')
            return int(port_str)
    except:
        pass

    return 9222


def get_websocket_url(port=9222):
    """
    手动获取 WebSocket URL
    """
    try:
        # 使用 http.client 而非 urllib.request（避免代理导致 localhost 502）
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/json/version")  # 注意：不带尾部斜杠
        response = conn.getresponse()

        if response.status != 200:
            raise Exception(f"HTTP {response.status}: {response.reason}")

        data = json.loads(response.read().decode())
        conn.close()

        ws_url = data.get("webSocketDebuggerUrl")
        if not ws_url:
            raise Exception("WebSocket URL not found in response")

        return ws_url

    except Exception as e:
        raise Exception(f"获取 WebSocket URL 失败: {e}")



# CDP_PORT_TO_SERVICE = {
#     9223: "openclaw-xuqu-chrome",
#     9224: "openclaw-code-chrome",
#     9225: "openclaw-code2-chrome",
#     9226: "openclaw-code3-chrome",
# }


# def _restart_browser_service(port):
#     """通过 systemd 重启对应端口的浏览器服务"""
#     service = CDP_PORT_TO_SERVICE.get(port)
#     if service:
#         print(f"正在重启浏览器服务 {service}...", file=sys.stderr)
#         os.system(f"XDG_RUNTIME_DIR=/run/user/0 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/0/bus systemctl --user restart {service}")
#     else:
#         print(f"未找到端口 {port} 对应的 systemd 服务，跳过重启", file=sys.stderr)





CDP_PORT_TO_SERVICE = {
    9223: "openclaw-xuqu-chrome",
    9224: "openclaw-code-chrome",
    9225: "openclaw-code2-chrome",
    9226: "openclaw-code3-chrome",
}

# macOS 上 launchd 的 label 前缀，需与 plist 文件名保持一致
LAUNCHD_LABEL_PREFIX = "com.openclaw."


def _restart_linux(service):
    """Linux: 通过 systemd --user 重启"""
    uid = os.getuid()
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    r = subprocess.run(
        ["systemctl", "--user", "restart", service],
        env=env, capture_output=True, text=True,
    )
    if r.returncode != 0:
        print(f"重启失败: {r.stderr.strip()}", file=sys.stderr)
    return r.returncode == 0


def _restart_macos(service):
    """macOS: 通过 launchd 重启"""
    uid = os.getuid()
    label = f"{LAUNCHD_LABEL_PREFIX}{service}"
    plist = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
    domain = f"gui/{uid}"
    target = f"{domain}/{label}"

    # 已加载的服务：kickstart -k 会先杀掉再重新拉起
    r = subprocess.run(
        ["launchctl", "kickstart", "-k", target],
        capture_output=True, text=True,
    )
    if r.returncode == 0:
        return True

    # 未加载：用 plist 重新注册
    if os.path.exists(plist):
        subprocess.run(["launchctl", "bootout", target], capture_output=True)
        r = subprocess.run(
            ["launchctl", "bootstrap", domain, plist],
            capture_output=True, text=True,
        )
        if r.returncode == 0:
            return True

    print(f"重启失败: {r.stderr.strip() or '未找到 ' + plist}", file=sys.stderr)
    return False


# def _restart_browser_service(port):
#     """重启对应端口的浏览器服务（Linux: systemd / macOS: launchd）"""
#     service = CDP_PORT_TO_SERVICE.get(port)
#     if not service:
#         print(f"未找到端口 {port} 对应的服务，跳过重启", file=sys.stderr)
#         return False

#     print(f"正在重启浏览器服务 {service}...", file=sys.stderr)
#     if sys.platform == "darwin":
#         return _restart_macos(service)
#     return _restart_linux(service)



IS_MACOS = platform.system() == "Darwin"


def _restart_browser_service(port):
    """重启对应端口的浏览器服务（Linux: systemd / macOS: launchd）"""
    service = CDP_PORT_TO_SERVICE.get(port)
    if not service:
        print(f"未找到端口 {port} 对应的服务，跳过重启", file=sys.stderr)
        return False

    print(f"正在重启浏览器服务 {service}...", file=sys.stderr)
    if IS_MACOS:
        return _restart_macos(service)
    return _restart_linux(service)



def connect_to_chrome(port=None, profile_name=None):
    """
    连接到真实 Chrome 实例

    Args:
        port: CDP 端口号，如果为 None 则从配置文件读取
        profile_name: profile 名称，用于从配置文件获取端口
    """
    try:
        # 导入 playwright
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise Exception("请先安装 playwright: pip install playwright")

    # 如果未指定端口，从配置文件读取
    if port is None:
        port = get_cdp_port_from_profile(profile_name)

    print(f"正在连接到 Chrome (端口 {port})...", file=sys.stderr)

    # 带重试的 CDP 连接（失败时自动重启浏览器服务）
    # 注意：get_websocket_url 和 connect_over_cdp 都必须纳入重试——
    # chrome 刚 acquire/重启后，/json/version 可达但 ws 接口可能短暂 ECONNREFUSED，
    # connect_over_cdp 会在这时失败，必须重试才能恢复
    max_retries = 3
    ws_url = None
    playwright = None
    browser = None
    for attempt in range(max_retries):
        try:
            ws_url = get_websocket_url(port)
            print(f"WebSocket URL: {ws_url}", file=sys.stderr)
            if playwright is not None:
                try:
                    playwright.stop()
                except Exception:
                    pass
                playwright = None
            # 卡死的 tab 会让 connect_over_cdp 一直等到超时，连接前先关掉（只查 HUNG_SWEEP_HOSTS 站点）
            try:
                sweep_hung_tabs(port)
            except Exception as exc:
                print(f"卡死 tab 检查出错（忽略）: {exc}", file=sys.stderr)
            playwright = sync_playwright().start()
            browser = playwright.chromium.connect_over_cdp(ws_url)
            break
        except Exception as e:
            if attempt < max_retries - 1:
                print(f"CDP 连接失败 (尝试 {attempt+1}/{max_retries}): {e}", file=sys.stderr)
                _restart_browser_service(port)
                time.sleep(10)
            else:
                raise

    # 关键：不创建新 context（避免 ERR_CONNECTION_CLOSED）
    # 直接使用 Chrome 已有的默认 context
    contexts = browser.contexts
    if not contexts:
        raise Exception("未找到已有的 context")

    context = contexts[0]
    print(f"✓ 已连接到 Chrome (contexts: {len(contexts)})", file=sys.stderr)

    return playwright, browser, context


def _page_target_id(context, page):
    """CDP targetId of a Playwright page ('' if it cannot be read, e.g. the page is closing)."""
    try:
        session = context.new_cdp_session(page)
        try:
            return session.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        finally:
            session.detach()
    except Exception:
        return ""


def _find_page_by_target_id(context, target_id, timeout_sec=20):
    """Find the page whose targetId matches. Waits with context.wait_for_event (not time.sleep) so Playwright
    keeps processing events and newly created tabs show up in context.pages."""
    seen = set()
    end = time.time() + timeout_sec
    while time.time() < end:
        for pg in list(context.pages):
            if id(pg) in seen:
                continue
            tid = _page_target_id(context, pg)
            if tid == target_id:
                return pg
            if tid:
                seen.add(id(pg))
        try:
            context.wait_for_event("page", timeout=1000)
        except Exception:
            pass
    return None


def open_new_tab(context, url="about:blank", port=None):
    """
    在 CDP 模式下安全地打开新标签页，静默开在后台，不切换用户正在看的标签。

    不使用 context.new_page()（会破坏 Chrome 网络栈），
    而是通过 CDP 的 Target.createTarget(background=True) 创建标签，再用 Playwright attach。
    /json/new 会把新标签切到前台，只在 createTarget 失败时兜底。
    之后在这个标签里点击、输入、截图、evaluate 都不需要切到前台（2026-11-26 在 9222 上用哨兵标签实测），
    所以这里不再 /json/activate、bring_to_front。

    Args:
        context: Playwright BrowserContext（connect_to_chrome 返回的）
        url: 初始 URL
        port: CDP 端口，None 则自动检测

    Returns:
        Playwright Page 对象
    """
    if port is None:
        # 从 context 的已有页面推断端口
        for p in [9222, 9223, 9224, 9225, 9226]:
            try:
                c = http.client.HTTPConnection("127.0.0.1", p, timeout=2)
                c.request("GET", "/json/version")
                resp = c.getresponse()
                if resp.status == 200:
                    c.close()
                    port = p
                    break
                c.close()
            except:
                pass
        if port is None:
            port = 9222

    # 优先通过 CDP HTTP API 创建新标签。
    # 不要先在当前页面执行 window.open：当前 renderer 一旦卡死，evaluate 会把调用方一起拖死。
    encoded_url = quote(url, safe=":/?#[]@!$&'()*+,;=%")
    new_tab_id = ""

    def create_tab_via_cdp():
        nonlocal new_tab_id
        try:
            cdp = context.browser.new_browser_cdp_session()
            try:
                new_tab_id = cdp.send("Target.createTarget", {"url": url, "background": True}).get("targetId", "")
            finally:
                try:
                    cdp.detach()
                except Exception:
                    pass
            if new_tab_id:
                print(f"后台创建新标签: {new_tab_id[:8]}...", file=sys.stderr)
                return
        except Exception as e:
            print(f"后台创建标签失败，改用 /json/new（会切到前台）: {e}", file=sys.stderr)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("PUT", f"/json/new?{encoded_url}")
            resp = conn.getresponse()
            tab_info = json.loads(resp.read().decode())
            conn.close()
            new_tab_id = tab_info.get("id", "")
            print(f"通过 CDP API 创建新标签: {new_tab_id[:8]}...", file=sys.stderr)
            return
        except Exception:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", f"/json/new?{encoded_url}")
            resp = conn.getresponse()
            tab_info = json.loads(resp.read().decode())
            conn.close()
            new_tab_id = tab_info.get("id", "")
            print(f"通过 CDP API(GET) 创建新标签: {new_tab_id[:8]}...", file=sys.stderr)

    try:
        page = None
        try:
            with context.expect_page(timeout=15000) as page_info:
                create_tab_via_cdp()
            page = page_info.value
        except Exception as e:
            print(f"expect_page 未捕获新标签: {e}", file=sys.stderr)
            if not new_tab_id:  # 标签本身没建成才重建；建成了就按 targetId 找，避免多开一个
                create_tab_via_cdp()
        if new_tab_id:
            # The first page event can belong to another process's tab when several processes share one
            # Chrome (the event sat queued while this process waited for a lock). Match by CDP targetId.
            if page is None or _page_target_id(context, page) != new_tab_id:
                if page is not None:
                    print(f"page 事件不是本进程的新标签 {new_tab_id[:8]}，按 targetId 重找", file=sys.stderr)
                page = _find_page_by_target_id(context, new_tab_id)
        else:
            # 没拿到 targetId 就认不出哪个是本进程的标签：page 事件或"最后一个页面"都可能是别的进程同时开的，
            # 不能拿来用（2026-12-05 去掉按页面数量取 pages[-1]），改走下面 context.new_page() 自己开
            raise RuntimeError("创建标签没拿到 targetId，无法确认是本进程的标签")
        if page is None:
            raise RuntimeError(f"new tab {new_tab_id[:8]} not visible in Playwright context")
    except Exception as e:
        print(f"CDP API 创建标签失败，回退到 context.new_page(): {e}", file=sys.stderr)
        if new_tab_id:  # 关掉找不到的那个孤儿标签
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", f"/json/close/{new_tab_id}")
                conn.getresponse()
                conn.close()
            except Exception:
                pass
        page = context.new_page()
        _claim_tab(context, page, port, url=url)
        return page

    # 不激活、不 bring_to_front：标签留在后台静默操作
    _claim_tab(context, page, port, new_tab_id, url=url)
    print(f"使用新页面: {page.url[:50]} (tab {page_owner_id(page)[:8]} 归进程 {os.getpid()})", file=sys.stderr)
    return page


def _claim_tab(context, page, port, target_id="", url=""):
    """记下这个 tab 归本进程所有：之后读写、关闭都只认这个 targetId（check_own_tab / close_own_tab）。"""
    try:
        page._owner_target_id = target_id or _page_target_id(context, page)
        page._owner_port = port
    except Exception:
        pass
    _registry_add(page_owner_id(page), port, url)


# ---------------------------------------------------------------------------
# 补关机制（Gemini / 元宝 / 豆包 / Kimi / DeepSeek / Grok 等共用，2026-12-05 加）：
#   open_new_tab 开的 tab 登记到 tmp/own-tabs/<targetId>.json（进程号、端口、打开时的站点）；
#   被 SIGTERM / SIGHUP / Ctrl-C 打断时按 targetId 直接走 CDP HTTP 关掉本进程的 tab 再退出；
#   被 kill -9 没来得及关的，下一个进程第一次开 tab 时补关——只关登记过的、原进程已不在、
#   还停在登记站点（或 about:blank / 错误页）的那个 targetId，别的 tab 一概不动。
# chatgpt-browser/query.py 自己有一套同样的登记（tmp/tabs/），它导入后把 TAB_REGISTRY_ENABLED 设成 False。
# ---------------------------------------------------------------------------

TAB_REGISTRY_ENABLED = True
OWN_TAB_REG_DIR = Path(__file__).resolve().parent / "tmp" / "own-tabs"
_OWN_ACTIVE = {}          # 本进程开着的 tab：targetId -> 端口
_REGISTRY_READY = False   # 本进程是否已装好信号处理、补关过一次


def _reg_http(port, path, timeout=5):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("GET", path)
        return c.getresponse().read().decode("utf-8", "replace")
    finally:
        c.close()


def _host_of(url):
    try:
        from urllib.parse import urlparse
        return (urlparse(url or "").hostname or "").lower()
    except Exception:
        return ""


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        return True   # 没权限等情况一律当它还活着，不动它的 tab


def _registry_remove(tid):
    _OWN_ACTIVE.pop(tid, None)
    try:
        (OWN_TAB_REG_DIR / f"{tid}.json").unlink(missing_ok=True)
    except Exception:
        pass


def _on_own_signal(signum, frame):
    """被信号打断：不经过 Playwright（可能正卡在半截调用里），按 targetId 走 CDP HTTP 关本进程的 tab，然后按原信号退出。"""
    for tid, port in list(_OWN_ACTIVE.items()):
        try:
            _reg_http(port, f"/json/close/{tid}", timeout=3)
            _registry_remove(tid)
            print(f"收到信号 {signum}，已关闭本进程的 tab {tid[:8]}", file=sys.stderr)
        except Exception:
            pass   # 没关掉就留着登记，下次补关
    import signal as _signal
    try:
        _signal.signal(signum, _signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    finally:
        os._exit(128 + int(signum))


def reap_orphan_tabs():
    """补关原进程已不在的登记 tab（见上面说明）。"""
    if not OWN_TAB_REG_DIR.is_dir():
        return
    lists = {}
    for f in OWN_TAB_REG_DIR.glob("*.json"):
        try:
            info = json.loads(f.read_text())
            pid, port, tid, host = int(info["pid"]), int(info["port"]), str(info["target_id"]), str(info.get("host") or "")
        except Exception:
            if time.time() - f.stat().st_mtime > 86400:
                f.unlink(missing_ok=True)
            continue
        if pid == os.getpid() or _pid_alive(pid):
            continue
        try:
            if port not in lists:
                lists[port] = {t.get("id"): t for t in json.loads(_reg_http(port, "/json/list"))}
        except Exception as exc:
            print(f"补关检查读不到端口 {port} 的 tab 列表（下次再试）: {exc}", file=sys.stderr)
            continue
        tab = lists[port].get(tid)
        if tab:
            url = tab.get("url") or ""
            if url.startswith(("about:blank", "chrome-error://")) or (host and _host_of(url) == host):
                try:
                    _reg_http(port, f"/json/close/{tid}")
                    print(f"补关上次没关掉的 tab {tid[:8]}（原进程 {pid} 已不在）", file=sys.stderr)
                except Exception as exc:
                    print(f"补关 tab {tid[:8]} 失败（下次再试）: {exc}", file=sys.stderr)
                    continue
            # 网址已换成别的站点：可能被人接手了，不关，只删登记
        f.unlink(missing_ok=True)


def _registry_setup():
    global _REGISTRY_READY
    if _REGISTRY_READY or not TAB_REGISTRY_ENABLED:
        return
    _REGISTRY_READY = True
    import signal as _signal
    for sig in (_signal.SIGTERM, _signal.SIGHUP, _signal.SIGINT):
        try:
            if _signal.getsignal(sig) in (_signal.SIG_DFL, _signal.default_int_handler, None):
                _signal.signal(sig, _on_own_signal)   # 调用方自己装了处理的不覆盖
        except Exception:
            pass   # 非主线程装不了，靠下次补关
    try:
        reap_orphan_tabs()
    except Exception as exc:
        print(f"补关遗留 tab 时出错（忽略）: {exc}", file=sys.stderr)


def _registry_add(tid, port, url):
    if not (TAB_REGISTRY_ENABLED and tid and port):
        return
    _registry_setup()
    _OWN_ACTIVE[tid] = port
    try:
        OWN_TAB_REG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = OWN_TAB_REG_DIR / f".{tid}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps({"pid": os.getpid(), "port": int(port), "target_id": tid,
                                   "host": _host_of(url), "created": int(time.time())}))
        tmp.replace(OWN_TAB_REG_DIR / f"{tid}.json")
    except Exception as exc:
        print(f"登记 tab 失败（不影响查询）: {exc}", file=sys.stderr)


def page_owner_id(page):
    return getattr(page, "_owner_target_id", "") or ""


def check_own_tab(context, page):
    """读写前核对：page 仍是本进程 open_new_tab 开的那个 tab（没被关掉、targetId 没变）。不是就报错。"""
    want = page_owner_id(page)
    if page.is_closed():
        raise RuntimeError(f"本进程的 tab {want[:8]} 已被关闭")
    if not want:
        return
    got = _page_target_id(context, page)
    if got and got != want:
        raise RuntimeError(f"tab 不是本进程开的那个（期望 {want[:8]}，实际 {got[:8]}）")


def close_own_tab(page, retries=3):
    """只关本进程 open_new_tab 开的那个 tab：先 page.close()，没关掉就按 targetId 走 CDP /json/close 兜底，
    最多 retries 次。绝不按 URL / 序号去关别的 tab（常驻 Chrome 里别的进程、用户自己的标签都不动）。"""
    if page is None:
        return True
    tid = page_owner_id(page)
    port = getattr(page, "_owner_port", None)

    def gone():
        if not (tid and port):
            return page.is_closed()
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/json/list")
            ids = {t.get("id") for t in json.loads(c.getresponse().read().decode())}
            c.close()
            return tid not in ids
        except Exception:
            return page.is_closed()

    for attempt in range(1, retries + 1):
        try:
            page.close()
        except Exception as exc:
            print(f"关闭本进程 tab 第 {attempt} 次失败: {exc}", file=sys.stderr)
        if not gone() and tid and port:
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c.request("GET", f"/json/close/{tid}")
                c.getresponse()
                c.close()
            except Exception:
                pass
        time.sleep(0.5)
        if gone():
            if tid:
                _registry_remove(tid)
            return True
        time.sleep(attempt)
    print(f"本进程 tab {tid[:8]} 关了 {retries} 次仍在（登记留着，下次运行补关）", file=sys.stderr)
    return False


# ---------------------------------------------------------------------------
# 卡死 tab 的检测与处理（Grok / Gemini / 元宝 / 豆包 / Kimi / DeepSeek 用，2026-12-05 加）：
#   某个 tab 的页面进程卡死（Runtime.evaluate 不回）时，connect_over_cdp 要挨个接管所有 tab，会被它拖到 30s 超时——
#   同一端口上的所有脚本（ChatGPT、Gemini…）都连不上；本进程对它的 page.evaluate 也会一直等下去。
#   1) sweep_hung_tabs：connect_to_chrome 连接前探一遍 HUNG_SWEEP_HOSTS 站点的 tab，连续两次不响应、
#      且不是别的活进程登记在用的，按 targetId 关掉。别的站点、用户的其他 tab 一概不探不动；
#   2) HangWatchdog：本进程自己的 tab 由后台线程定时探，连续 strikes 次不响应就按 targetId 关掉，
#      主线程卡住的 Playwright 调用随之报错，调用方换新 tab 重试。
# ---------------------------------------------------------------------------

# 这些站点的 tab 由 open_new_tab 开、登记在 tmp/own-tabs（活进程在用的不动）。chatgpt.com 不在内：
# ChatGPT 脚本用自己的登记（tmp/tabs/），这里看不出它的 tab 是否有活进程在用，避免误关
HUNG_SWEEP_HOSTS = {"grok.com", "gemini.google.com", "yuanbao.tencent.com", "www.doubao.com",
                    "www.kimi.com", "chat.deepseek.com"}


def probe_tab(port, target_id, timeout=8):
    """探 tab 的页面进程：timeout 秒内执行完 1+1 返回 True；超时（卡死）返回 False；
    连不上 / 其他错误（tab 已关、库不支持等）返回 None——说不清就不当卡死处理。"""
    try:
        from websockets.sync.client import connect as _ws_connect
        ws = _ws_connect(f"ws://127.0.0.1:{port}/devtools/page/{target_id}", open_timeout=timeout,
                         close_timeout=2, max_size=None, proxy=None)
    except TimeoutError:
        return False
    except Exception:
        return None
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": "1+1", "returnByValue": True}}))
        end = time.time() + timeout
        while True:
            left = end - time.time()
            if left <= 0:
                return False
            msg = json.loads(ws.recv(timeout=left))
            if msg.get("id") == 1:
                return msg.get("result", {}).get("result", {}).get("value") == 2 or None
    except TimeoutError:
        return False
    except Exception:
        return None
    finally:
        try:
            ws.close()
        except Exception:
            pass


def _registry_owner(tid):
    try:
        return int(json.loads((OWN_TAB_REG_DIR / f"{tid}.json").read_text())["pid"])
    except Exception:
        return 0


def sweep_hung_tabs(port, hosts=None, timeout=8):
    """关掉指定站点里卡死的 tab（见上面说明），返回关掉的 targetId 列表。"""
    hosts = HUNG_SWEEP_HOSTS if hosts is None else hosts
    if not hosts:
        return []
    try:
        tabs = [t for t in json.loads(_reg_http(port, "/json/list"))
                if t.get("type") == "page" and t.get("id") and _host_of(t.get("url")) in hosts]
    except Exception as exc:
        print(f"卡死检查读不到端口 {port} 的 tab 列表（跳过）: {exc}", file=sys.stderr)
        return []
    if not tabs:
        return []

    def is_hung(t):
        pid = _registry_owner(t["id"])
        if pid and pid != os.getpid() and _pid_alive(pid):
            return False   # 别的活进程在用：由它自己的看门狗处理
        return all(probe_tab(port, t["id"], timeout) is False for _ in range(2))

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(8, len(tabs))) as ex:
        hung = [t for t, bad in zip(tabs, ex.map(is_hung, tabs)) if bad]
    closed = []
    for t in hung:
        tid = t["id"]
        try:
            _reg_http(port, f"/json/close/{tid}")
            (OWN_TAB_REG_DIR / f"{tid}.json").unlink(missing_ok=True)
            closed.append(tid)
            print(f"已关闭卡死的 tab {tid[:8]}（{_host_of(t.get('url'))}，连续两次 {timeout}s 不响应，"
                  f"留着会拖死端口 {port} 上所有 CDP 连接）", file=sys.stderr)
        except Exception as exc:
            print(f"关闭卡死的 tab {tid[:8]} 失败: {exc}", file=sys.stderr)
    return closed


class HangWatchdog:
    """后台线程盯着本进程的 tab（open_new_tab 认领的那个 targetId），卡死就关掉它，hung 置 True。
    用法：dog = HangWatchdog(page) …… finally: dog.stop()"""

    def __init__(self, page, interval=15, timeout=10, strikes=3):
        import threading
        self.tid = page_owner_id(page)
        self.port = getattr(page, "_owner_port", None)
        self.interval, self.timeout, self.strikes = interval, timeout, strikes
        self.hung = False
        self._stop = threading.Event()
        if self.tid and self.port:
            threading.Thread(target=self._run, name="tab-hang-watchdog", daemon=True).start()

    def _run(self):
        bad = 0
        while not self._stop.wait(self.interval):
            alive = probe_tab(self.port, self.tid, self.timeout)
            if self._stop.is_set():
                return
            bad = bad + 1 if alive is False else 0
            if bad < self.strikes:
                continue
            self.hung = True
            print(f"本进程的 tab {self.tid[:8]} 连续 {bad} 次 {self.timeout}s 不响应，判定卡死，按 targetId 关掉",
                  file=sys.stderr)
            try:
                _reg_http(self.port, f"/json/close/{self.tid}")
            except Exception as exc:
                print(f"关闭卡死的 tab {self.tid[:8]} 失败: {exc}", file=sys.stderr)
            return

    def stop(self):
        self._stop.set()


_LOCK_DIR = Path(__file__).resolve().parent / "tmp"


class cdp_input_lock:
    """同一个 Chrome（按 CDP 端口区分）上所有网页脚本（DeepSeek / Grok / Gemini …）共用的跨进程锁：
    同一时刻只有一个进程在"开页→输入→提交"，避免几个进程同时抢焦点、把字打进别人的 tab。提交后就释放，
    等回答时各进程在自己的 tab 里并行。"""

    def __init__(self, port, timeout_sec=900):
        self.path = _LOCK_DIR / f"cdp-input-{port}.lock"
        self.timeout_sec = timeout_sec
        self.fh = None

    def __enter__(self):
        import fcntl
        _LOCK_DIR.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "w")
        end = time.time() + self.timeout_sec
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.time() > end:
                    self.fh.close()
                    raise TimeoutError(f"等 {self.path.name} 输入锁超过 {self.timeout_sec}s")
                time.sleep(1)

    def __exit__(self, *exc):
        import fcntl
        try:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        finally:
            self.fh.close()
        return False


def inject_cookies(context, cookies):
    """
    在已有 context 中注入 cookies（用于登录态保持）
    """
    if not cookies:
        return

    print(f"正在注入 {len(cookies)} 个 cookies...")
    context.add_cookies(cookies)
    print("✓ Cookies 注入成功")


def save_cookies(context, filename="cookies.pkl"):
    """
    保存 cookies 到文件
    """
    import pickle

    cookies = context.cookies()
    with open(filename, "wb") as f:
        pickle.dump(cookies, f)

    print(f"✓ 已保存 {len(cookies)} 个 cookies 到 {filename}")


def load_cookies(filename="cookies.pkl"):
    """
    从文件加载 cookies
    """
    import pickle
    import os

    if not os.path.exists(filename):
        return None

    with open(filename, "rb") as f:
        cookies = pickle.load(f)

    print(f"✓ 已加载 {len(cookies)} 个 cookies 从 {filename}")
    return cookies


def verify_anti_detection(page):
    """
    验证反检测效果
    """
    results = page.evaluate("""
    () => {
        return {
            webdriver: navigator.webdriver,
            plugins: navigator.plugins.length,
            languages: navigator.languages,
            platform: navigator.platform,
            hardwareConcurrency: navigator.hardwareConcurrency,
            deviceMemory: navigator.deviceMemory,
            userAgent: navigator.userAgent,
            chrome: window.chrome !== undefined,
            permissions: navigator.permissions !== undefined,
        }
    }
    """)

    print("\n=== 浏览器指纹检测结果 ===")
    print(f"  navigator.webdriver: {results['webdriver']}")
    print(f"  插件数量: {results['plugins']}")
    print(f"  语言: {results['languages']}")
    print(f"  平台: {results['platform']}")
    print(f"  CPU 核心数: {results['hardwareConcurrency']}")
    print(f"  设备内存: {results.get('deviceMemory', 'N/A')} GB")
    print(f"  User-Agent: {results['userAgent'][:50]}...")
    print(f"  window.chrome: {results['chrome']}")
    print(f"  navigator.permissions: {results['permissions']}")

    # 检查是否通过基本反检测
    if results['webdriver'] is not None and results['webdriver'] != False:
        print("\n⚠️  警告: navigator.webdriver 不是 undefined 或 false")
    else:
        print("\n✓ 反检测验证通过")

    return results


if __name__ == "__main__":
    import sys
    # 测试连接
    try:
        playwright, browser, context = connect_to_chrome()

        # 获取页面（不用 context.new_page()，避免破坏网络栈）
        page = context.pages[0] if context.pages else open_new_tab(context)

        # 验证反检测
        verify_anti_detection(page)

        # 清理
        browser.close()
        playwright.stop()

    except Exception as e:
        print(f"✗ 连接失败: {e}")
