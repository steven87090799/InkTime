#include <Arduino.h>
#include <Preferences.h>
#include <esp_system.h>

#include "offline_schedule_core.h"
#include "queue_client_core.h"
#include "max_awake_recovery_core.h"

static void require(bool condition, const char *detail) {
  if (condition) return;
  Serial0.printf("INKTIME_QEMU_FAIL %s\n", detail);
  Serial0.flush();
  for (;;) delay(1000);
}

void setup() {
  Serial0.begin(115200);
  Serial0.printf("INKTIME_QEMU_START chip=%s cores=%d psram=%u free_heap=%u\n",
                 ESP.getChipModel(), ESP.getChipCores(),
                 static_cast<unsigned>(ESP.getPsramSize()),
                 static_cast<unsigned>(ESP.getFreeHeap()));
  auto retry = inktime::buildOfflineRetryPlan(1000, 2, 1900, 1001);
  require(retry.sleepUntilEpoch == 1001, "retry missed imminent slot");
  require(!retry.serverProvided, "accepted invalid server retry");
  require(inktime::validStoredOfflineRetryEpoch(1000, 1001, 1001), "lost imminent persisted retry");
  require(!inktime::validStoredOfflineRetryEpoch(1001, 1001, 1001), "reused stale retry");
  for (int i = 1; i <= 64; ++i) {
    const auto padded = inktime::buildOfflineRetryPlan(1000, 2, -1, 1000 + i);
    require(padded.sleepUntilEpoch > 1000U
            && padded.sleepUntilEpoch <= 1000U + static_cast<uint64_t>(i),
            "retry crossed slot");
  }

  auto failure = inktime::ackDecision(503, 0);
  require(failure == inktime::AckDecision::Retry, "transient ACK lost");
  require(inktime::ackDecision(503, inktime::kQueueRetryLimit)
              == inktime::AckDecision::Stop, "unbounded ACK retry");
  require(inktime::queueManifestDecision(200, true, inktime::kQueueManifestMaxBytes + 1,
              true, 1) == inktime::QueueManifestDecision::Reject, "oversized manifest accepted");
  inktime::MaxAwakeRecoveryState state = {};
  for (uint32_t crash = 0; crash < 7; ++crash) {
    const auto count = inktime::recordMaxAwakeTimeout(state);
    require(count <= inktime::kMaxAwakeRecoveryMaximum, "backoff progression exceeded cap");
    if (crash >= 2) {
      require(inktime::shouldEnterMaxAwakeSafeSleep(state), "missing safe sleep");
      inktime::markMaxAwakeSafeSleepCompleted(state);
      require(!inktime::shouldEnterMaxAwakeSafeSleep(state), "wake could not leave safe sleep");
    }
  }

  Preferences prefs;
  require(prefs.begin("qemuqa", false), "NVS open");
  const uint8_t seen = prefs.getUChar("pass", 0);
  if (seen == 0) {
    require(prefs.putLong64("retry", static_cast<int64_t>(retry.sleepUntilEpoch)) == sizeof(int64_t),
            "NVS write retry epoch");
    require(prefs.putUChar("pass", 1) == sizeof(uint8_t), "NVS write phase");
    prefs.end();
    Serial0.println("INKTIME_QEMU_PHASE1_NVS_WRITTEN");
  } else {
    require(seen == 1, "NVS phase corrupt");
    require(prefs.getLong64("retry", 0) == static_cast<int64_t>(retry.sleepUntilEpoch),
            "NVS did not survive power cycle");
    prefs.end();
    Serial0.println("INKTIME_QEMU_PHASE2_NVS_RESTORED");
  }
  Serial0.println("INKTIME_QEMU_PASS");
  Serial0.flush();
}
void loop() { delay(1000); }
