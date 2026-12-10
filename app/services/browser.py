"""Browser factory: Playwright driving the installed Google Chrome."""

from playwright.sync_api import sync_playwright


def create_page(timeout_ms=20000):
    """Launch a maximized headed Chrome and return (pw, browser, page)."""
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(
            channel="chrome", headless=False, args=["--start-maximized"]
        )
        context = browser.new_context(no_viewport=True)
        context.set_default_timeout(timeout_ms)
        # A no-op listener stops Playwright auto-dismissing dialogs, so the
        # operator answers them in Chrome (verified in Gate 0).
        context.on("dialog", lambda dialog: None)
        return pw, browser, context.new_page()
    except Exception:
        pw.stop()
        raise
