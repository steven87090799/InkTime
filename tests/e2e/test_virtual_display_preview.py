from __future__ import annotations

from hashlib import sha256
from threading import Thread
from urllib.parse import urlparse

import pytest
from PIL import Image
from werkzeug.serving import make_server

from inktime.app.workers.runner import WorkerRunner
from tests.conftest import create_admin


playwright_api = pytest.importorskip("playwright.sync_api")


def test_browser_quick_preview_never_shows_a_formal_frame_for_this_job(app):
    create_admin(app)
    publisher = app.extensions["inktime_release_publisher"]
    formal = publisher.publish(
        [("formal", Image.new("RGB", (480, 800), "gold"))],
        profile_key="safe_4c", dither="none", color_distance="rgb", dither_strength=0,
    )
    pointers = publisher.pointer_snapshot(["safe_4c"])
    settings = app.extensions["inktime_settings_repository"]
    settings.update("render.profile", "safe_4c", changed_by="test", source_ip="test")
    image = app.config["INKTIME_PHOTO_DIR"] / "local-preview.png"
    image.parent.mkdir(exist_ok=True)
    Image.effect_noise((800, 480), 100).convert("RGB").save(image)

    server = make_server("127.0.0.1", 0, app, threaded=True)
    server_thread = Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with playwright_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            expect = playwright_api.expect

            def enqueue_and_open():
                page.goto(base + "/maintenance")
                with page.expect_response(lambda response: response.url.endswith("/maintenance/virtual-display")) as event:
                    page.get_by_role("button", name="掃描並送到虛擬墨水屏").click()
                assert event.value.status == 202
                job_id = event.value.json()["id"]
                page.get_by_role("link", name="開啟本次虛擬畫面").click()
                expect(page.locator("#connection-state")).to_have_text("等待本次測試")
                assert job_id in urlparse(page.url).query
                assert WorkerRunner(app).run_once() == 1
                return job_id

            page.goto(base + "/login")
            page.locator('[name="username"]').fill("admin")
            page.locator('[name="password"]').fill("very-safe-passphrase")
            page.get_by_role("button", name="登入", exact=True).click()
            page.wait_for_url("**/dashboard")

            page.goto(base + "/virtual-display")
            expect(page.locator("#meta-release")).to_have_text(formal["release_id"], timeout=15000)
            enqueue_and_open()
            expect(page.locator("#connection-state")).to_have_text("這次沒有產生畫面", timeout=15000)
            expect(page.locator("#placeholder-detail")).to_contain_text("v6 AI 安全分析")
            expect(page.locator("#stat-frames")).to_have_text("0")

            settings.update("render.content_mode", "photo_only", changed_by="test", source_ip="test")
            job_id = enqueue_and_open()
            expect(page.locator("#stat-frames")).to_have_text("1", timeout=15000)
            manifest = page.request.get(base + f"/api/v1/virtual-display/manifest?job_id={job_id}").json()
            expect(page.locator("#meta-release")).to_have_text(manifest["release_id"])
            assert manifest["release_id"] != formal["release_id"]
            frame = manifest["files"][0]
            expect(page.locator("#meta-sha")).to_have_text(frame["sha256"])
            payload = page.request.get(base + manifest["download_base_url"] + frame["name"]).body()
            assert sha256(payload).hexdigest() == frame["sha256"]
            assert publisher.pointer_snapshot(["safe_4c"]) == pointers
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)
