import pytest

# 公開中のサイトを実ブラウザで開く確認。playwright（とブラウザ）を入れた環境でだけ動かす
async_playwright = pytest.importorskip("playwright.async_api").async_playwright

@pytest.mark.asyncio
async def test_frontend_tabs_and_buttons():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        # Navigate to public or local UI
        await page.goto("https://aircon.example.com/", wait_until="networkidle")

        # 1. Verify default tab is ops
        assert await page.evaluate("() => activeTab") == "ops"
        assert await page.locator("#tab-ops").get_attribute("aria-selected") == "true"
        assert await page.locator("#tab-settings").get_attribute("aria-selected") == "false"

        # 2. Click Settings Tab
        await page.click("#tab-settings")
        await page.wait_for_timeout(300)
        assert await page.evaluate("() => activeTab") == "settings"
        assert await page.locator("#tab-settings").get_attribute("aria-selected") == "true"
        assert await page.locator("#save").is_visible()
        assert await page.locator("#add-wall").is_visible()

        # 3. Click back to Ops Tab
        await page.click("#tab-ops")
        await page.wait_for_timeout(300)
        assert await page.evaluate("() => activeTab") == "ops"
        assert await page.locator("#tab-ops").get_attribute("aria-selected") == "true"
        assert await page.locator("#tune").is_visible()

        # 4. Ensure no unhandled JavaScript runtime errors
        assert len(errors) == 0, f"Frontend JavaScript errors: {errors}"

        await browser.close()
