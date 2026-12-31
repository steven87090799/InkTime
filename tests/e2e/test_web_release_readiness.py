"""Browser regressions for queued simulator input and explicit publication."""
from __future__ import annotations

import json
import os
from threading import Thread

import pytest
from werkzeug.serving import make_server

from inktime.app.domain.rendering.system_presets import DEFAULT_RENDER_PROFILE

playwright_api = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.skipif(not os.environ.get("INKTIME_E2E_URL"), reason="只在 E2E 環境執行")


@pytest.fixture
def release_console(app):
    # Separate app and DB: publication here cannot affect the primary smoke run
    # or a real installation even when the configured smoke URL is non-local.
    app.extensions["inktime_auth_repository"].create_user("release-fixture", "browser-testing-only")
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with playwright_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            base = f"http://127.0.0.1:{server.server_port}"
            page.goto(base + "/login")
            page.get_by_label("帳號").fill("release-fixture")
            page.get_by_label("密碼", exact=True).fill("browser-testing-only")
            page.get_by_role("button", name="登入", exact=True).click()
            page.wait_for_url("**/dashboard")
            yield page, base
            browser.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_simulator_drains_accepted_work_and_eventually_renders_latest_input(release_console):
    page, base = release_console
    expect = playwright_api.expect
    fixture_png = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000a49444154789c636000000002000148afa4710000000049454e44ae426082"
    )
    state = {"capacity": False, "initial_finished": False, "busy": 0, "accepted": []}

    def submit(route):
        data = route.request.post_data_buffer
        if not state["accepted"]:
            assert b'filename="inktime-default-sample.png"' in data
            state["accepted"].append(data)
            route.fulfill(status=202, json={"status_url": "/api/v1/jobs/e2e-sample"})
        elif not state["capacity"]:
            state["busy"] += 1
            route.fulfill(status=429, json={"error_code": "RENDER-009", "message": "預覽佇列已滿"})
        else:
            state["accepted"].append(data)
            route.fulfill(status=202, json={"status_url": "/api/v1/jobs/e2e-latest"})

    def status(route):
        is_initial = route.request.url.endswith("e2e-sample")
        if is_initial and not state["initial_finished"]:
            route.fulfill(json={"status": "running"})
            return
        result_url = "/fixture-preview.svg?source=" + ("stale" if is_initial else "latest")
        route.fulfill(json={"status": "completed", "result": {
            "original": result_url, "legacy": result_url, "new": result_url,
            "source_size": "1 × 1", "payload_bytes": 1, "render_ms": 1, "legacy_render_ms": 1,
            "preset": "latest-fixture", "dither": "nearest", "palette": [],
        }})

    page.route("**/api/v1/rendering/compare", submit)
    page.route("**/api/v1/jobs/e2e-*", status)
    page.route("**/fixture-preview.svg?*", lambda route: route.fulfill(
        content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"/>'
    ))
    page.goto(base + "/simulator")
    expect(page.locator("#simulator-status")).to_contain_text("Server 正在")
    for filename in ("intermediate.png", "latest.png"):
        page.locator("#photo-input").set_input_files(
            {"name": filename, "mimeType": "image/png", "buffer": fixture_png}
        )
    preset = page.locator("#preset")
    latest_preset = preset.locator("option").nth(1).get_attribute("value")
    assert latest_preset
    preset.select_option(latest_preset)
    expect(page.locator("#simulator-status")).to_contain_text("目前工作完成後")
    assert len(state["accepted"]) == 1 and state["busy"] == 0

    state["initial_finished"] = True
    expect(page.locator("#simulator-status")).to_contain_text("預覽工作已滿")
    expect(page.locator("#new-image")).to_be_hidden()
    # Keep the two shared slots unavailable past the old 1+2 second retry
    # window. The fourth rejection is deterministic, without a fixed sleep.
    for _ in range(3):
        page.wait_for_event("response", predicate=lambda response: response.status == 429, timeout=10000)
    assert state["busy"] >= 4
    state["capacity"] = True
    expect(page.locator("#simulator-status")).to_contain_text("A/B 預覽完成", timeout=10000)
    expect(page.locator("#new-image")).to_have_attribute("src", "/fixture-preview.svg?source=latest")
    download = page.locator("#download-result")
    expect(download).to_have_attribute("href", "/fixture-preview.svg?source=latest")
    assert len(state["accepted"]) == 2
    assert b'filename="latest.png"' in state["accepted"][-1]
    assert ('name="preset"\r\n\r\n' + latest_preset + "\r\n").encode() in state["accepted"][-1]
    page.locator("#save-preset").click()
    dialog = page.get_by_role("dialog", name="儲存自訂 Preset")
    dialog.locator("#inktime-confirm-input").fill("驗收 Preset")
    dialog.get_by_role("button", name="確認", exact=True).click()
    expect(preset.locator("option").filter(has_text="驗收 Preset（自訂）")).to_have_count(1)
    state["capacity"] = False
    page.locator("#photo-input").set_input_files(
        {"name": "next.png", "mimeType": "image/png", "buffer": fixture_png}
    )
    expect(download).to_be_hidden()
    assert download.get_attribute("href") is None


def test_playlist_preview_identifies_current_device_after_connection_failure(app, release_console):
    page, base = release_console
    expect = playwright_api.expect
    devices = app.extensions["inktime_device_repository"]
    first, _ = devices.create("客廳相框")
    second, _ = devices.create("書房相框")
    requests = []

    def preview(route):
        device_id = route.request.post_data_json["device_id"]
        requests.append(device_id)
        if device_id == first:
            route.fulfill(json={"outcome": "not_prepared", "message": "尚未準備第一台的清單"})
        else:
            assert device_id == second
            route.abort()

    app.extensions["inktime_schedule_repository"].update(
        "display_prepare", {"config": {"device_ids": [first, second]}}, "Asia/Taipei",
    )
    page.route("**/api/v1/schedules/display_prepare/preview", preview)
    page.goto(base + "/schedules")
    panel = page.locator("#schedule-display_prepare")
    panel.locator("textarea[name=config]").fill(json.dumps({"device_ids": [second]}))
    dialog = page.get_by_role("dialog", name="選擇 Playlist 裝置")
    for choice, name in ((first, "客廳相框"), ("2", "書房相框")):
        panel.get_by_role("button", name="預覽實際 Playlist").click()
        expect(dialog).to_contain_text(name)
        dialog.locator("#inktime-confirm-input").fill(choice)
        dialog.get_by_role("button", name="確認", exact=True).click()
        expect(dialog).to_be_hidden()
        expect(panel.locator(".test-status")).to_contain_text(name)
        if choice == first:
            expect(panel.locator(".test-status")).to_contain_text("尚未準備第一台的清單")
    expect(panel.locator(".test-status")).to_contain_text("請重試")
    expect(panel.locator(".test-status")).not_to_contain_text("尚未準備第一台的清單")
    assert requests == [first, second]


def test_photo_path_and_shared_navigation_fit_narrow_screens(app, release_console, monkeypatch):
    page, base = release_console
    monkeypatch.setitem(app.config, "INKTIME_PHOTO_DIR", "/photos/" + "long-photo-library-path-" * 10)
    for width in (320, 390, 768):
        page.set_viewport_size({"width": width, "height": 850})
        for route in ("/photos", "/maintenance", "/dashboard"):
            page.goto(base + route)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), (width, route)


def test_publish_requires_confirmation_and_review_filters_fit_mobile(release_console):
    page, base = release_console
    expect = playwright_api.expect
    page.goto(base + "/review/photos")
    for width in (320, 360, 390, 430, 900, 1051):
        page.set_viewport_size({"width": width, "height": 850})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), width
        assert page.locator("#review-filter").evaluate("element => element.scrollWidth <= element.clientWidth + 1"), width
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(base + "/rendering")
    calls = []
    page.on("request", lambda request: calls.append(request) if request.method == "POST"
            and request.url.endswith("/api/v1/releases") else None)
    dialog = page.get_by_role("dialog", name="確認正式發布")
    for selector in ("#publish", "#publish-all"):
        page.locator(selector).click()
        expect(dialog).to_contain_text("實體相框下次同步時可能換圖")
        dialog.get_by_role("button", name="取消").click()
        expect(dialog).to_be_hidden()
        assert not calls
    publish_api = "**/api/v1/releases"
    page.route(publish_api, lambda route: route.fulfill(
        status=422, json={"message": "這次沒有符合發布條件的照片"},
    ))
    page.locator("#publish").click()
    dialog.get_by_role("button", name="確認", exact=True).click()
    status = page.locator("#release-action-status")
    expect(status).to_have_attribute("role", "alert")
    expect(status).to_contain_text("這次沒有符合發布條件的照片")
    expect(page.locator("#publish")).to_be_enabled()
    assert page.url.endswith("/rendering")
    assert len(calls) == 1
    assert calls[0].post_data_json["profile_keys"] == [DEFAULT_RENDER_PROFILE]
    calls.clear()
    page.unroute(publish_api)
    page.locator("#publish-all").click()
    expect(dialog).to_contain_text("所有面板 Profile")
    with page.expect_response(lambda response: response.url.endswith("/api/v1/releases")) as result:
        dialog.get_by_role("button", name="確認", exact=True).click()
    assert result.value.status == 202
    page.wait_for_url("**/jobs/*")
    assert len(calls) == 1
    assert set(calls[0].post_data_json["profile_keys"]) == {"safe_4c", "gdep073e01_6c", "gdey073d46_7c"}
    assert calls[0].headers.get("idempotency-key")
