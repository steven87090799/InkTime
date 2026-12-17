#include <cassert>
#include <cstdint>
#include <ctime>
#include <map>
#include <string>
#include <sys/time.h>
#include "offline_schedule_core.h"

struct String : std::string {
  using std::string::string;
  using std::string::operator=;
  bool isEmpty() const { return empty(); }
};
struct Config { int tz_offset_minutes = 0, prefetch_lead_minutes = 5; String button_wake_action = "local_next"; } cfg;
constexpr time_t kPairingMinimumEpoch = 1600000000;
constexpr uint64_t kNtpDueIntervalSeconds = 7 * 86400;
constexpr time_t monday = 1800000000;
static time_t now, snapshot, lastNtp, rtc;
static bool ntpAvailable = true, rtcWritable = true, incorrectReadback = false;
static int ntpRequests, localCycles, reports;
static uint32_t elapsed;
static time_t fakeTime(time_t*) { return now; }
static int fakeSetTime(const timeval* value, void*) { now = value->tv_sec; return 0; }
#define time fakeTime
#define settimeofday fakeSetTime
void applyFixedTimezoneWithoutNtp(int) {}
bool loadLastTimeEpoch(time_t& value) { value = snapshot; return value != 0; }
void saveLastTimeEpoch(time_t value) { snapshot = value; }
bool loadLastNtpEpoch(time_t& value) { value = lastNtp; return value != 0; }
void saveLastNtpEpoch(time_t value) { lastNtp = value; }
uint32_t millis() { return elapsed; }
void delay(unsigned ms) { elapsed += ms; }
void configTime(long, int, const char*, const char*, const char*) {
  ++ntpRequests;
  if (ntpAvailable) now = monday + 10 * 86400;
}
bool getLocalTime(tm* out, int) { localtime_r(&now, out); return now >= kPairingMinimumEpoch; }
constexpr int SNTP_SYNC_STATUS_COMPLETED = 1;
int sntp_get_sync_status() { return ntpAvailable ? 1 : 0; }
struct { bool ntp_sync_attempted, ntp_sync_succeeded; uint32_t ntp_sync_ms; } runtimeTelemetry;
struct {
  bool held = false;
  bool forceNetworkRefresh() const { return held; }
  bool readRtc(time_t& value) { value = rtc; return value != 0; }
  bool writeRtc(time_t value) {
    if (rtcWritable) rtc = incorrectReadback ? value - 60 : value;
    return rtcWritable;
  }
} photoPainter;

bool deviceAuthInvalid = false, networkClosedForDisplay = false;
void reportDeviceStatus(Config&, bool updated) { assert(!networkClosedForDisplay && !updated); ++reports; }
void closeWakeHttpSession() {}
constexpr int WIFI_OFF = 0;
struct { void disconnect(bool, bool) {} void mode(int) {} } WiFi;
void esp_wifi_stop() {}

struct {
  std::map<String, uint32_t> values;
  bool begin(const char*, bool) { return true; }
  void end() {}
  bool getBool(const char* key, bool fallback) { return values.count(key) ? values.at(key) != 0 : fallback; }
  size_t putBool(const char* key, bool value) { values[key] = value; return 1; }
  bool isKey(const char* key) { return values.count(key); }
  bool remove(const char* key) { return values.erase(key); }
  size_t putULong(const char* key, uint32_t value) { values[key] = value; return 4; }
  uint32_t getULong(const char* key, uint32_t fallback) {
    return values.count(key) ? values.at(key) : fallback;
  }
} prefs;
void recordNvsWrite() {}

bool enhancedNetworkWakeRequested, enhancedOfflineRetryWakeRequested;
Config g_cfg;
static int64_t retry, storedBound;
static uint8_t storedAttempt;
bool loadOfflineRetryState(uint8_t& attempt, int64_t& epoch, int64_t& bound) {
  epoch = retry; bound = storedBound; attempt = storedAttempt; return retry != 0;
}
static bool offlineRetryStored;
bool saveOfflineRetryState(uint8_t attempt, int64_t epoch, int64_t bound) {
  storedAttempt = attempt; retry = epoch; storedBound = bound;
  return true;
}
static bool offlineScheduleTxnBlocked, offlineDeliveryModeMismatchDetected, offlineScheduleTransientFailure;
static bool currentPrefetchOnly, currentDisplaySkipped;
static String lastDeviceWarningCode, lastDeviceWarningMessage;
static String lastDeviceErrorCode, lastDeviceErrorMessage;
static int downloads;
bool downloadOfflineScheduleAndFrames(Config&) { ++downloads; return true; }
bool downloadLatestPhotoBin(Config&) { assert(false); return false; }
bool shouldSkipCurrentDisplay(Config&) { return false; }
bool loadOfflineScheduledLocalFrame(Config&, time_t, bool) { return true; }
static bool active = true, fixed = true;
bool activeOfflineEpochs(const Config&, time_t, time_t& display, time_t& end, time_t& prefetch) {
  display = monday + 7200; end = monday + 86400; prefetch = 0; return active;
}
bool runtimeSyncFields(const Config&, time_t, String& strategy, String&) {
  strategy = fixed ? "fixed_daily" : "first_display_lead"; return true;
}
time_t fixedDailySyncEpoch(const String&, time_t) { return monday + 86400; }
bool offlinePrefetchWake(const Config&, time_t) { return false; }
bool offlineFixedDailySyncDue(const Config&, time_t) { return false; }
void runOfflineLocalCycle() { ++localCycles; }

/* PRODUCTION */

int main() {
  tm local{};
  now = monday + 86400;
  snapshot = lastNtp = monday;
#if INKTIME_PHOTOPAINTER_ENABLED
  bool recovery = false;
  timerDecision(recovery, 0);
  assert(recovery && enhancedNetworkWakeRequested && localCycles == 0);
  assert(syncTime(cfg, local, recovery) && rtc == now && ntpRequests == 1);
  enhancedNetworkWakeRequested = false;
  timerDecision(recovery, 0);
  assert(!recovery && !enhancedNetworkWakeRequested && localCycles == 1);
  rtc = 0; rtcWritable = false;
  assert(!syncTime(cfg, local, true));
  rtcWritable = true; incorrectReadback = true;
  assert(!syncTime(cfg, local, true));
  incorrectReadback = false; rtc = 0; ntpAvailable = false;
  assert(!syncTime(cfg, local, true) && elapsed >= 15000);
  time_t wake, sync;
  retry = monday + 900;
  offlineScheduleDeadlines(cfg, monday, wake, sync, false);
  assert(wake == retry && sync == retry);
  offlineScheduleDeadlines(cfg, monday, wake, sync, true);
  assert(wake == monday + 900 && sync == wake);
  rtc = wake;
  timerDecision(recovery, 0);
  assert(!recovery && enhancedNetworkWakeRequested && retry > rtc);
  active = false; retry = 0; storedAttempt = 0;
  offlineScheduleDeadlines(cfg, monday, wake, sync, false);
  assert(wake == monday + 900 && sync == wake && retry == 0);
  offlineScheduleDeadlines(cfg, monday, wake, sync, true);
  assert(wake == retry && sync == retry);
  retry = 0; active = true; fixed = false;
  offlineScheduleDeadlines(cfg, monday, wake, sync, false);
  assert(sync == monday + 6900 && wake == sync);
  assert(!manualDownload(cfg, true) && downloads == 0);
  photoPainter.held = true;
  assert(manualDownload(cfg, true) && downloads == 1);
  photoPainter.held = false;
  cfg.button_wake_action = "check_new";
  assert(manualDownload(cfg, true) && downloads == 2);
  assert(!manualDownload(cfg, false) && downloads == 2);
#else
  assert(syncTime(cfg, local) && now == monday + 86400 && ntpRequests == 0);
  now = monday + 8 * 86400;
  assert(syncTime(cfg, local) && ntpRequests == 1);
  // Cold boot with only a persisted TLS time floor. A second seed in syncTime
  // must not mistake this snapshot for a running system clock.
  now = 0;
  assert(!seedTimeFromRtc(cfg, local) && now == snapshot);
  ntpAvailable = false;
  assert(!syncTime(cfg, local) && ntpRequests == 2);
  now += 86400;  // Deep sleep advanced the untrusted clock after a failed NTP attempt.
  assert(!seedTimeFromRtc(cfg, local) && prefs.getBool("clock_floor", false));
  ntpAvailable = true;
  assert(syncTime(cfg, local) && !prefs.isKey("clock_floor") && ntpRequests == 3);
#endif
  stopNetworkBeforeDisplay(nullptr);
  assert(networkClosedForDisplay && reports == 0);
  networkClosedForDisplay = false;
  stopNetworkBeforeDisplay(&cfg);
  assert(networkClosedForDisplay && reports == 1);
  assert(pendingRefreshDuration() == 0);
  saveCompletedRefresh(27000);
  saveCompletedRefresh(0);
  assert(pendingRefreshDuration() == 27000);
  saveCompletedRefresh(31000);
  assert(pendingRefreshDuration() == 31000);
}
