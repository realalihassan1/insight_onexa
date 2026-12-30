"""
Render JavaScript-only pages with the Chromium that Playwright already
installs for the directory extractor. Used only when the plain HTML of a
page has almost no readable text.

If the browser is not installed the caller carries on with the plain HTML
and reports that the page could not be rendered.
"""

import logging
import threading

logger = logging.getLogger(__name__)
RENDER_TIMEOUT_MS = 20000
_slots = threading.BoundedSemaphore(2)  # Chromium is heavy: at most two at once
_SKIP = {"image", "media", "font"}


class RenderError(RuntimeError):
    """The page could not be rendered."""


def _launch(playwright):
    """Playwright's own Chromium, else the Chrome or Edge already on this computer."""
    try:
        return playwright.chromium.launch(headless=True)
    except Exception as exc:  # noqa: BLE001 - only a missing browser has an alternative
        if "Executable doesn't exist" not in str(exc):
            raise
        for channel in ("chrome", "msedge"):
            try:
                return playwright.chromium.launch(headless=True, channel=channel)
            except Exception:  # noqa: BLE001
                continue
        raise


def render(url, *, user_agent, check_url):
    """Return (final_url, html). check_url(url) must raise for forbidden addresses."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RenderError("The page needs JavaScript and no browser is installed on the server.") from exc

    allowed = {}

    def route_request(route):
        request = route.request
        if request.resource_type in _SKIP:
            return route.abort()
        host = request.url.split("/", 3)[:3]
        key = "/".join(host)
        if key not in allowed:
            try:
                check_url(request.url)
                allowed[key] = request.url.startswith(("http://", "https://"))
            except ValueError:
                allowed[key] = False
        return route.continue_() if allowed[key] else route.abort()

    with _slots:
        try:
            with sync_playwright() as p:
                browser = _launch(p)
                try:
                    context = browser.new_context(user_agent=user_agent, service_workers="block")
                    context.route("**/*", route_request)
                    page = context.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=RENDER_TIMEOUT_MS)
                    try:
                        page.wait_for_load_state("networkidle", timeout=6000)
                    except Exception:  # noqa: BLE001 - chatty pages never become idle
                        pass
                    return page.url, page.content()
                finally:
                    browser.close()
        except Exception as exc:  # noqa: BLE001 - reported to the caller as one clear reason
            logger.warning("Rendering %s failed: %s", url, str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__)
            missing = "Executable doesn't exist" in str(exc)
            raise RenderError("The page needs JavaScript and no browser is installed on the server." if missing
                              else "The page needs JavaScript and could not be rendered.") from exc
