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


def _cleanup_tabs_before_connect(port):
    """连接前通过 CDP HTTP API 关闭可能导致卡死的残留标签页"""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/json/list")
        resp = conn.getresponse()
        tabs = json.loads(resp.read().decode())
        conn.close()

        closed = 0
        for tab in tabs:
            url = tab.get("url", "")
            tab_type = tab.get("type", "")
            # 保留 chrome:// 页面和 ChatGPT 页面，只清理其他残留标签
            if tab_type == "page" and not url.startswith("chrome://") and not url.startswith("chrome-extension://") and "chatgpt.com" not in url:
                tab_id = tab.get("id", "")
                if tab_id:
                    try:
                        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        c.request("GET", f"/json/close/{tab_id}")
                        c.getresponse()
                        c.close()
                        closed += 1
                    except:
                        pass
        if closed:
            print(f"已关闭 {closed} 个残留标签", file=sys.stderr)
            time.sleep(1)
    except Exception as e:
        print(f"清理标签时出错（忽略）: {e}", file=sys.stderr)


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


CDP_PORT_TO_SERVICE = {
    9223: "openclaw-xuqu-chrome",
    9224: "openclaw-code-chrome",
    9225: "openclaw-code2-chrome",
    9226: "openclaw-code3-chrome",
}


def _restart_browser_service(port):
    """通过 systemd 重启对应端口的浏览器服务"""
    service = CDP_PORT_TO_SERVICE.get(port)
    if service:
        print(f"正在重启浏览器服务 {service}...", file=sys.stderr)
        os.system(f"XDG_RUNTIME_DIR=/run/user/0 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/0/bus systemctl --user restart {service}")
    else:
        print(f"未找到端口 {port} 对应的 systemd 服务，跳过重启", file=sys.stderr)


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


def open_new_tab(context, url="about:blank", port=None):
    """
    在 CDP 模式下安全地打开新标签页。

    不使用 context.new_page()（会破坏 Chrome 网络栈），
    而是通过 CDP HTTP API 创建标签，再用 Playwright attach。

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
    original_count = len(context.pages)
    new_tab_id = ""

    def create_tab_via_cdp():
        nonlocal new_tab_id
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
        try:
            with context.expect_page(timeout=15000) as page_info:
                create_tab_via_cdp()
            page = page_info.value
        except Exception as e:
            print(f"expect_page 未捕获新标签，回退轮询: {e}", file=sys.stderr)
            create_tab_via_cdp()
            page = None
            for _ in range(30):
                pages = context.pages
                if len(pages) > original_count:
                    page = pages[-1]
                    break
                time.sleep(0.5)
            if page is None:
                raise RuntimeError("new tab not visible in Playwright context")
    except Exception as e:
        print(f"CDP API 创建标签失败，回退到 context.new_page(): {e}", file=sys.stderr)
        return context.new_page()

    # 激活新标签
    if new_tab_id:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", f"/json/activate/{new_tab_id}")
            conn.getresponse()
            conn.close()
        except Exception:
            pass

    try:
        page.bring_to_front(timeout=5000)
    except Exception:
        pass
    print(f"使用新页面: {page.url[:50]}", file=sys.stderr)
    return page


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
