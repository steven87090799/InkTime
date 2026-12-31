"""Run the 7.3-inch production routines with clock, radio, NVS and FAT I/O substituted."""
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
FIRMWARE = ROOT / "esp32/ink-display-7C-photo"


def section(source, start, end):
    offset = source.index(start)
    return source[offset:source.index(end, offset)]


@pytest.mark.parametrize("profile", ["original", "enhanced", "storage"])
def test_wake_recovery_across_boots(tmp_path, profile):
    compiler = shutil.which("g++") or shutil.which("clang++")
    assert compiler, "Hosted firmware tests require a C++ compiler"
    sketch = (FIRMWARE / "ink-display-7C-photo.ino").read_text(encoding="utf-8")
    if profile == "storage":
        source = (FIRMWARE / "photopainter_support.cpp").read_text(encoding="utf-8")
        functions = section(source, "bool PhotoPainterSupport::loadFormalFrame(", "bool PhotoPainterSupport::convertFrame")
        fixture = "formal_frame_read_harness.cpp"
    else:
        functions = section(sketch, "static bool localTimeFromSystemClock", "static bool normalizedBackendBase")
        functions += section(sketch, "static void stopNetworkBeforeDisplay(Config *onlineConfig) {", "static constexpr uint32_t kPairingPoll")
        functions += section(sketch, "static void saveCompletedRefresh", "void reportDeviceStatus(Config &cfg, bool displayUpdated) {")
        if profile == "enhanced":
            functions += section(sketch, "static time_t scheduleOfflineRecovery(", "\n#endif")
            functions += section(sketch, "static void offlineScheduleDeadlines", "\n#endif")
            functions += "bool manualDownload(Config& cfg, bool userButtonWake) {\n"
            functions += section(sketch, "    if (userButtonWake &&", "    if (timerRequestedNetwork")
            functions += "  return false;\n}\n"
            functions += "void timerDecision(bool& recoverOfflineClock, time_t rtcEpoch) {\n"
            functions += section(sketch, "    recoverOfflineClock = !photoPainter.readRtc", "    enhancedNetworkWakeRequested = true;")
            functions += "    enhancedNetworkWakeRequested = true;\n}\n"
        fixture = "wake_recovery_harness.cpp"
    harness = (ROOT / "tests/fixtures/firmware" / fixture).read_text(encoding="utf-8")
    unit = tmp_path / "test.cpp"
    unit.write_text(harness.replace("/* PRODUCTION */", functions), encoding="utf-8")
    binary = tmp_path / "test"
    subprocess.run(  # noqa: S603 - repository-owned host regression
        [compiler, "-std=c++17", f"-DINKTIME_PHOTOPAINTER_ENABLED={int(profile == 'enhanced')}",
         "-I", str(FIRMWARE), str(unit), "-o", str(binary)], check=True,
    )
    subprocess.run([str(binary)], check=True)  # noqa: S603


def test_wake_decisions_reach_their_online_and_local_consumers():
    source = (FIRMWARE / "ink-display-7C-photo.ino").read_text(encoding="utf-8")
    setup = source[source.index("void setup() {"):]
    assert setup.index("runOfflineLocalCycle(true)") < setup.index("recoverOfflineClock = !photoPainter")
    assert setup.index("recoverOfflineClock = !photoPainter") < setup.index("if (!connectWiFi(g_cfg))")
    failure = section(setup, "if (!connectWiFi(g_cfg))", "// Pairing is a one-time")
    assert failure.index("if (enhancedNetworkWakeRequested) scheduleOfflineRecovery") < failure.index("runOfflineLocalCycle()")
    assert failure.index("scheduleOfflineRecovery") < failure.index("sleepUntilNextSchedule")
    assert setup.index("syncTime(g_cfg, timeinfo, recoverOfflineClock)") < setup.index("if (recoverOfflineClock && !hasTime)")
    assert setup.index("if (recoverOfflineClock && !hasTime)") < setup.index("downloadDailyPhotoBin(g_cfg)")
    download = section(source, "bool downloadDailyPhotoBin(Config &cfg) {", "static void appendStatusReportedAt")
    manual = section(download, "if (userButtonWake &&", "if (timerRequestedNetwork")
    assert 'cfg.button_wake_action == "check_new" || photoPainter.forceNetworkRefresh()' in manual
    assert manual.index("downloadOfflineScheduleAndFrames(cfg)") < manual.index("loadOfflineScheduledLocalFrame(")
    assert "offlineScheduleDeadlines(cfg, nowEpoch, wake, sync, false);" in source
    assert "offlineScheduleDeadlines(cfg, nowEpoch, wakeEpoch, syncEpoch, true);" in source


def test_completed_duration_is_consumed_only_after_server_acceptance():
    source = (FIRMWARE / "ink-display-7C-photo.ino").read_text(encoding="utf-8")
    draw = section(source, "bool drawFromFrameData(const Config &cfg) {", "void sleepUntilNextSchedule")
    assert "if (updated) saveCompletedRefresh(lastRefreshDurationMs);" in draw
    assert "display.hibernate();\n  if (panelWaitFailed) return false;\n  saveCompletedRefresh(lastRefreshDurationMs);" in draw
    report = section(source, "void reportDeviceStatus(Config &cfg, bool displayUpdated) {", "void initDisplay")
    assert 'payload["display_updated"] = displayUpdated;' in report
    assert 'payload["last_refresh_duration_ms"] = pendingDuration ? pendingDuration : lastRefreshDurationMs;' in report
    assert report.index("countedHttpPost") < report.index("pendingDuration && status == HTTP_CODE_OK")
    assert report.index('String(receipt["status"] | "") == "ok"') < report.index('prefs.remove("refresh_ms")')
