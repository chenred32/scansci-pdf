"""Institutional login via stealth browser. Replaces Selenium for WebVPN/CARSI/EZProxy login."""

from __future__ import annotations

import json
import time
import atexit
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

try:
    from .browser_backend import launch
    from .browser_backend import BACKEND_CAMOUFOX, BACKEND_EGO_LITE, BACKEND_PATCHRIGHT
    from .browser_backend import is_available as _browser_backend_available
    _HAS_BROWSER = any(
        _browser_backend_available(b)
        for b in (BACKEND_PATCHRIGHT, BACKEND_CAMOUFOX)
    )
except ImportError:
    launch = None  # type: ignore[assignment]
    BACKEND_EGO_LITE = "ego-lite"
    _browser_backend_available = lambda *a, **k: False  # noqa: E731
    _HAS_BROWSER = False
from .log import get_logger

log = get_logger()


class PersistentBrowser:
    """Keeps a stealth browser alive across multiple operations.

    Login once, reuse the same browser for all subsequent downloads.
    The WebVPN session stays valid because the browser instance never closes.
    """

    def __init__(self):
        self._browser = None
        self._context = None
        self._page = None
        self._cookies_saved = False

    @property
    def is_alive(self) -> bool:
        if self._browser is None:
            return False
        try:
            self._page.url  # noqa: B018
            return True
        except Exception:
            self._cleanup()
            return False

    def get_page(self, config: dict[str, Any] | None = None):
        """Get or create the browser page. Returns (context, page)."""
        if self.is_alive:
            return self._context, self._page
        return self._start(config)

    def _start(self, config: dict[str, Any] | None = None):
        """Start a new browser instance. Restores saved state if available."""
        if not _HAS_BROWSER and not _browser_backend_available(BACKEND_EGO_LITE, config):
            raise RuntimeError(
                "no browser backend available. Run: pip install patchright "
                "(or pip install 'scansci-pdf[camoufox]')"
            )
        log.info("   [browser] Starting persistent browser...")
        self._browser = launch(
            headless=False, humanize=True,
            args=["--disable-features=CrossOriginOpenerPolicy"],
            config=config,
        )
        self._context = self._browser.new_context()
        self._page = self._context.new_page()

        if config:
            self._restore_state(config)

        return self._context, self._page

    def _restore_state(self, config: dict[str, Any]):
        """Restore saved cookies and localStorage into the browser."""
        from .config import DATA_DIR
        cache_dir = Path(config.get("cache_dir", str(DATA_DIR / "cache")))
        state_file = cache_dir / "browser_state.json"
        if not state_file.exists():
            return
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            log.info("   [browser] browser_state.json corrupted, starting fresh")
            return

        cookies = state.get("cookies", [])
        if cookies:
            try:
                self._context.add_cookies(cookies)
                log.info(f"   [browser] Restored {len(cookies)} cookies")
            except Exception as e:
                log.info(f"   [browser] Cookie restore warning: {e}")

        storage = state.get("localStorage", {})
        for origin, items in storage.items():
            try:
                self._page.goto(origin, wait_until="commit", timeout=10000)
                for key, value in items.items():
                    self._page.evaluate(f"localStorage.setItem({json.dumps(key)}, {json.dumps(value)})")
            except Exception as e:
                log.info(f"   [browser] localStorage restore failed for {origin}: {e}")

        log.info("   [browser] Browser state restored")

    def save_cookies(self, config: dict[str, Any]):
        """Save current browser state (cookies + localStorage) to disk."""
        if not self._context:
            return
        try:
            from .config import DATA_DIR
            cache_dir = Path(config.get("cache_dir", str(DATA_DIR / "cache")))
            cache_dir.mkdir(parents=True, exist_ok=True)

            cookies = self._context.cookies()

            localStorage = {}
            for page in self._context.pages:
                try:
                    url = page.url
                    if url.startswith("http"):
                        from urllib.parse import urlparse
                        origin = f"{urlparse(url).scheme}://{urlparse(url).hostname}"
                        items = page.evaluate("""
                            (() => {
                                const items = {};
                                for (let i = 0; i < localStorage.length; i++) {
                                    const key = localStorage.key(i);
                                    items[key] = localStorage.getItem(key);
                                }
                                return items;
                            })()
                        """)
                        if items:
                            localStorage[origin] = items
                except Exception:
                    pass

            state = {"cookies": cookies, "localStorage": localStorage}
            state_file = cache_dir / "browser_state.json"
            state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")

            cookie_file = cache_dir / "instsci-cookies.json"
            cookie_data = [
                {"name": c["name"], "value": c["value"], "domain": c.get("domain", ""), "path": c.get("path", "/")}
                for c in cookies
            ]
            cookie_file.write_text(json.dumps(cookie_data, indent=2, ensure_ascii=False), encoding="utf-8")

            netscape_file = cache_dir / "instsci-cookies.txt"
            from .browser_cookies import cookies_to_netscape
            netscape_file.write_text(cookies_to_netscape(cookies), encoding="utf-8")

            self._cookies_saved = True
            log.info(f"   [browser] Saved {len(cookies)} cookies + {len(localStorage)} localStorage origins")
        except Exception as e:
            log.info(f"   [browser] Failed to save state: {e}")

    def _cleanup(self):
        """Close browser gracefully."""
        try:
            if self._browser:
                self._browser.close()
        except Exception:
            pass
        self._browser = None
        self._context = None
        self._page = None

    def close(self):
        """Explicitly close the browser."""
        self._cleanup()
        log.info("   [browser] Persistent browser closed")


# Module-level singleton
_browser = PersistentBrowser()
atexit.register(_browser.close)


def get_browser(config: dict[str, Any] | None = None):
    """Get the persistent browser singleton. Returns (browser, context, page)."""
    context, page = _browser.get_page(config)
    return _browser, context, page


def save_browser_cookies(config: dict[str, Any]):
    """Save cookies from the persistent browser."""
    _browser.save_cookies(config)


def close_browser():
    """Close the persistent browser."""
    _browser.close()


def _save_cookies_json(cookies: list[dict[str, Any]], cookie_file: Path) -> None:
    """Save cookies in JSON format (scansci-pdf compatible)."""
    cookie_data = [
        {"name": c["name"], "value": c["value"], "domain": c.get("domain", ""), "path": c.get("path", "/")}
        for c in cookies
    ]
    cookie_file.parent.mkdir(parents=True, exist_ok=True)
    cookie_file.write_text(
        json.dumps(cookie_data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def _save_cookies_netscape(cookies: list[dict[str, Any]], cookie_file: Path) -> None:
    """Save cookies in Netscape format (browser import compatible)."""
    from .browser_cookies import cookies_to_netscape
    cookie_file.write_text(cookies_to_netscape(cookies), encoding="utf-8")


def _import_to_browser(cookie_file: Path, config: dict[str, Any]) -> int:
    """Import cookies into browser. Returns count imported."""
    try:
        from .browser_engine import import_cookies, is_available
        if not is_available(config):
            log.info("   [browser] browser not running, skipping auto-import")
            return 0
        count = import_cookies(cookie_file, config)
        log.info(f"   [browser] Imported {count} cookies into browser")
        return count
    except Exception as exc:
        log.info(f"   [browser] Could not auto-import to browser: {exc}")
        return 0


def open_login_browser(
    url: str,
    config: dict[str, Any],
    *,
    cookie_file: Path,
    detect_login: Any = None,
    max_wait: int = 300,
    auto_import: bool = True,
    keep_alive: bool = False,
    publisher: str = "",
    save_session: Callable[[Any], int] | None = None,
    open_context: Callable[[], Any] | None = None,
) -> bool | tuple[bool, Any, Any] | tuple[bool, None, None, None]:
    """Open a visible stealth browser for interactive login.

    Args:
        url: Login URL to open.
        config: scansci-pdf config dict.
        cookie_file: Path to save captured cookies (JSON).
        detect_login: Optional callable(browser_context, page) -> bool for custom login detection.
        max_wait: Max seconds to wait for login.
        auto_import: Whether to auto-import cookies into browser.
        keep_alive: If True, return (True, context, page) without closing browser.
        publisher: Publisher name for remote assist display.
        save_session: Optional publisher-specific session writer. Returns saved cookie count.
        open_context: Optional factory for an existing application browser profile.

    Returns:
        True if login succeeded, or (True, context, page) if keep_alive.
    """
    log.info("[browser] 请在打开的浏览器中登录，程序会自动检测并保存会话。")

    failed = (False, None, None, None) if keep_alive else False
    remote = None
    browser = None
    context = None
    leave_open = False
    try:
        if not _HAS_BROWSER and not _browser_backend_available(BACKEND_EGO_LITE, config):
            log.info("   [browser] no browser backend installed")
            return failed

        if int(config.get("remote_assist_port", 0)) > 0 and save_session is None:
            from .remote_assist import RemoteAssist
            remote = RemoteAssist(config, publisher=publisher)
            remote.start()
            remote.update_url(url)

        if open_context is None:
            browser = launch(headless=False, humanize=True,
                             args=["--disable-features=CrossOriginOpenerPolicy"],
                             config=config)
            context = browser.new_context()
        else:
            context = open_context()
        page = context.new_page()

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            log.info("[browser] 页面加载未完成，可以在浏览器中继续登录。")

        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if page.is_closed():
                log.info("[browser] 登录窗口已关闭。")
                return failed
            if remote:
                remote.update_url(page.url)

            # A custom detector is authoritative: when it says "not yet", the
            # generic URL-shape fallback below must NOT confirm the login —
            # it used to bless an unauthenticated redirect to the publisher
            # (cookie count > 3) as success for CARSI/EZProxy (#29, #62).
            cookies = None
            if detect_login is not None:
                ready = detect_login(context, page)
            elif not any(marker in page.url.lower() for marker in ("login", "cas", "sso")):
                cookies = context.cookies()
                ready = len(cookies) > 3
            else:
                ready = False
            if not ready:
                # Drive browser events while the user follows the SSO redirect.
                page.wait_for_timeout(1_000)
                continue

            if save_session is not None:
                saved = save_session(context)
                if not saved:
                    log.info("[browser] 未取得可保存的出版商会话 Cookie。")
                    return failed
            else:
                cookies = context.cookies() if cookies is None else cookies
                _save_cookies_json(cookies, cookie_file)
                netscape_path = cookie_file.with_suffix(".txt")
                _save_cookies_netscape(cookies, netscape_path)
                if auto_import:
                    _import_to_browser(netscape_path, config)
                saved = len(cookies)
            log.info(f"[browser] 登录成功，已保存 {saved} 个 Cookie。")
            leave_open = keep_alive
            return (True, context, page) if keep_alive else True

        log.info("[browser] 登录超时。")
        return failed

    except Exception as exc:
        log.info(f"[browser] 登录流程结束（{type(exc).__name__}）。")
        return failed
    finally:
        if remote:
            remote.stop()
        resource = browser if browser is not None else context
        if resource is not None and not leave_open:
            try:
                resource.close()
            except Exception:
                pass


def webvpn_login(config: dict[str, Any]) -> bool:
    """Login to WebVPN via stealth browser."""
    from .sources.instsci import _get_webvpn_base
    base = _get_webvpn_base(config)
    if not base:
        log.info("   [WebVPN] No base URL configured")
        return False

    from .config import DATA_DIR
    cache_dir = Path(config.get("cache_dir", str(DATA_DIR / "cache")))
    # Canonical name matches the loader in instsci.instsci_cookie_path; the
    # loader also accepts the legacy underscore variant for migration.
    cookie_file = cache_dir / "instsci-cookies.json"

    return open_login_browser(base, config, cookie_file=cookie_file, max_wait=600)


def carsi_login(
    publisher: str,
    config: dict[str, Any],
    *,
    login_url: str,
    domains: list[str],
    max_wait: int = 600,
) -> bool:
    """Login to CARSI federated authentication via stealth browser."""
    from .config import DATA_DIR
    cache_dir = Path(config.get("cache_dir", str(DATA_DIR / "cache"))) / "carsi_cookies"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cookie_file = cache_dir / f"{publisher}.json"

    from . import sciencedirect_carsi

    if sciencedirect_carsi.is_hust_sciencedirect(publisher, config):
        def confirm_hust_access(context: Any, _page: Any) -> bool:
            return any(sciencedirect_carsi.has_hust_access(tab) for tab in context.pages)

        return open_login_browser(
            sciencedirect_carsi.HUST_CARSI_PORTAL,
            config,
            cookie_file=cookie_file,
            detect_login=confirm_hust_access,
            max_wait=max_wait,
            publisher=publisher,
            save_session=lambda context: sciencedirect_carsi.save_session_cookies(context, config),
            open_context=lambda: sciencedirect_carsi.open_hust_context(config),
        )

    def _detect(context: Any, page: Any) -> bool:
        try:
            current_url = page.url
            on_publisher = any(d in current_url for d in domains)
            on_login = any(x in current_url.lower() for x in ("login", "institutional", "wayf", "saml", "cas", "idp"))
            if not on_publisher or on_login:
                return False
            # The URL gate alone false-positives: some publishers bounce the
            # unauthenticated visitor to their homepage, which passes the URL
            # check before the user has seen the IdP (#29). Require a
            # federated-auth artifact — completing CARSI always leaves a
            # Shibboleth/SAML session cookie or an IdP-domain (.edu.cn)
            # cookie in the context.
            for c in context.cookies():
                name = (c.get("name") or "").lower()
                dom = (c.get("domain") or "").lower()
                if "shibsession" in name or "saml" in name or "idp" in dom or dom.endswith(".edu.cn"):
                    return True
            return False
        except Exception:
            return False

    return open_login_browser(
        login_url,
        config,
        cookie_file=cookie_file,
        detect_login=_detect,
        max_wait=max_wait,
    )


def ezproxy_login(config: dict[str, Any]) -> bool:
    """Login to EZProxy via stealth browser."""
    from .sources.ezproxy import _ezproxy_origin, _is_proxy_domain

    origin = _ezproxy_origin(config)
    if not origin:
        log.info("   [EZProxy] No ezproxy_login_url configured")
        return False

    from .config import DATA_DIR
    cache_dir = Path(config.get("cache_dir", str(DATA_DIR / "cache")))
    cookie_file = cache_dir / "ezproxy_cookies.json"

    # Land on the bare /login endpoint: it is the only URL that reliably
    # challenges. /login?url=<target> skips straight to the raw publisher on
    # hostname-rewriting deployments and never authenticates (#62).
    login_url = f"{origin}/login"

    def _detect(context: Any, page: Any) -> bool:
        try:
            parsed = urlparse(page.url)
            path_q = f"{parsed.path}?{parsed.query}".lower()
            if "/login" in path_q or "wayf" in path_q or "shibboleth" in path_q:
                return False
            # The authentication signal is the proxy's own session cookie —
            # not the URL shape. "URL is not a login page" used to pass the
            # moment an unauthenticated visitor was redirected to the raw
            # publisher, saving 17 publisher cookies and zero proxy
            # cookies as a "successful" login (#62).
            for c in context.cookies():
                if _is_proxy_domain(c.get("domain") or ""):
                    return True
            host = (parsed.hostname or "").lower()
            return _is_proxy_domain(host)
        except Exception:
            return False

    return open_login_browser(
        login_url,
        config,
        cookie_file=cookie_file,
        detect_login=_detect,
        max_wait=600,  # SSO + 2FA is human-paced; 180s wastes the run (#62)
    )
