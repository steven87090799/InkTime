#include <cassert>
#include <cstring>
#include <vector>

#include "photopainter_core.h"
#include "content_notice_core.h"
#include "photopainter_wake_core.h"
#include "max_awake_recovery_core.h"
#include "offline_schedule_core.h"
#include "power_policy.h"
#include "photopainter_sensor_power.h"

using namespace inktime;

static uint8_t nativePixel(const std::vector<uint8_t>& frame, uint16_t x, uint16_t y) {
  return readPacked4(frame.data(), static_cast<size_t>(y) * kPhotoPainterWidth + x);
}

struct SensorSleepBus {
  bool asleep = false;
  bool wakeFails = false;
  bool sleepAckLost = false;
  uint32_t elapsedMs = 0U;
  std::vector<uint16_t> commands;

  bool writeCommand(uint8_t address, uint16_t command, bool replaySafe) {
    assert(address == 0x70U);  // No writes to the shared PMIC/RTC/codecs.
    assert(!replaySafe);      // An accepted sleep with lost ACK is not replayed.
    commands.push_back(command);
    if (command == 0x3517U) {
      if (wakeFails) return false;
      asleep = false;
      return true;
    }
    assert(command == 0xB098U);  // ID reads/conversions are forbidden here.
    assert(!asleep && elapsedMs >= 1U);
    asleep = true;
    return !sleepAckLost;
  }
};

static void testUnusedSensorSleep() {
  using namespace photopainter_sensor;
  for (bool alreadyAsleep : {false, true}) {
    SensorSleepBus bus;
    bus.asleep = alreadyAsleep;
    assert(disableMeasurements(bus, [&](uint32_t ms) { bus.elapsedMs += ms; })
           == SleepResult::CommandAccepted);
    assert(bus.asleep);
    assert(bus.commands == std::vector<uint16_t>({0x3517U, 0xB098U}));
  }
  SensorSleepBus absent;
  absent.wakeFails = true;
  assert(disableMeasurements(absent, [&](uint32_t ms) { absent.elapsedMs += ms; })
         == SleepResult::WakeFailed);
  assert(absent.commands.size() == 1U && absent.elapsedMs == 0U);

  SensorSleepBus uncertain;
  uncertain.sleepAckLost = true;
  assert(disableMeasurements(uncertain, [&](uint32_t ms) { uncertain.elapsedMs += ms; })
         == SleepResult::SleepUnconfirmed);
  assert(uncertain.asleep && uncertain.commands.size() == 2U);
}

static void testContentNoticeOverlay() {
  assert(parseContentNotice("empty_library") == ContentNotice::EmptyLibrary);
  assert(parseContentNotice("analysis_required") == ContentNotice::AnalysisRequired);
  assert(parseContentNotice("no_eligible_photos") == ContentNotice::NoEligiblePhotos);
  assert(parseContentNotice("network_error") == ContentNotice::None);
  assert(parseContentNotice(nullptr) == ContentNotice::None);
  struct NoticeCase {
    ContentNotice kind;
    const uint8_t* bitmap;
  };
  const NoticeCase cases[] = {
    {ContentNotice::EmptyLibrary, kContentNoticeEmptyLibrary},
    {ContentNotice::AnalysisRequired, kContentNoticeAnalysisRequired},
    {ContentNotice::NoEligiblePhotos, kContentNoticeNoEligiblePhotos},
  };
  constexpr uint16_t footerTop = kPhotoPainterHeight - 44U;
  constexpr uint16_t textTop = footerTop + (44U - kContentNoticeTextHeight) / 2U;
  constexpr uint16_t textLeft = (kPhotoPainterWidth - kContentNoticeTextWidth) / 2U;
  for (const NoticeCase& notice : cases) {
    std::vector<uint8_t> normal(kPhotoPainterFrameBytes, 0x33);
    std::vector<uint8_t> rotated(kPhotoPainterFrameBytes, 0x33);
    assert(overlayContentNotice(normal.data(), normal.size(), notice.kind, DisplayRotation::Rotate0));
    assert(overlayContentNotice(rotated.data(), rotated.size(), notice.kind, DisplayRotation::Rotate180));
    // The server rotates a landscape photo clockwise for transport. The
    // PhotoPainter's default rotation turns it clockwise again, so its native
    // buffer is upside down relative to the original landscape layout.
    size_t textPixels = 0;
    for (uint16_t y = 0; y < kPhotoPainterHeight; ++y) {
      for (uint16_t x = 0; x < kPhotoPainterWidth; ++x) {
        uint8_t expected = 3;  // original photo above the footer
        if (y >= footerTop) expected = y < footerTop + 2U ? 0U : 1U;
        if (y >= textTop && y < textTop + kContentNoticeTextHeight
            && x >= textLeft && x < textLeft + kContentNoticeTextWidth) {
          const size_t bit = (y - textTop) * kContentNoticeTextWidth + x - textLeft;
          if (notice.bitmap[bit / 8U] & (0x80U >> (bit % 8U))) {
            expected = 0U;
            ++textPixels;
          }
        }
        assert(nativePixel(rotated, x, y) == expected);
        assert(nativePixel(normal, kPhotoPainterWidth - 1U - x, kPhotoPainterHeight - 1U - y)
               == expected);
      }
    }
    assert(textPixels > 100U);
    const auto unchanged = normal;
    assert(!overlayContentNotice(normal.data(), normal.size() - 1, notice.kind, DisplayRotation::Rotate0));
    assert(!overlayContentNotice(normal.data(), normal.size(), ContentNotice::None, DisplayRotation::Rotate0));
    assert(normal == unchanged);
  }
}

int main() {
  const int64_t currentEpoch = 1793448000;
  const int64_t fallBackTarget = currentEpoch + 25 * 60 * 60;
  assert(validLegacyRefreshEpoch(
    currentEpoch, fallBackTarget, kLegacyWakeLimitSeconds + kLegacyWakeRemainderSeconds));
  assert(validLegacyRefreshEpoch(
    currentEpoch + kLegacyWakeLimitSeconds, fallBackTarget, kLegacyWakeRemainderSeconds));
  assert(!validLegacyRefreshEpoch(fallBackTarget, fallBackTarget, kLegacyWakeLimitSeconds));
  assert(!validLegacyRefreshEpoch(0, fallBackTarget, kLegacyWakeLimitSeconds));
  for (const int status : {-1, 408, 429, 500, 503, 599}) {
    assert(transientOfflineHttpFailure(status));
    assert(allowOfflineCachedFormalFrame(transientOfflineHttpFailure(status), true, false, false));
  }
  for (const int status : {200, 400, 401, 403, 404, 409}) {
    assert(!transientOfflineHttpFailure(status));
    assert(!allowOfflineCachedFormalFrame(transientOfflineHttpFailure(status), true, false, false));
  }
  assert(!allowOfflineCachedFormalFrame(true, false, false, false));
  assert(!allowOfflineCachedFormalFrame(true, true, true, false));
  assert(!allowOfflineCachedFormalFrame(true, true, false, true));
  assert(transientOfflineHttpFailure(200, true));
  assert(!transientOfflineHttpFailure(200, false));
  assert(!transientOfflineHttpFailure(401, true));
  assert(!transientOfflineHttpFailure(403, true));
  testContentNoticeOverlay();
  testUnusedSensorSleep();
  uint8_t powerAttempt = 0U;
  const uint64_t recoveryIntervals[] = {900U, 1800U, 3600U, 3600U};
  for (const uint64_t expected : recoveryIntervals) {
    assert(powerRecoverySeconds(powerAttempt) == expected);
    powerAttempt = nextPowerRecoveryAttempt(powerAttempt);
  }
  assert(powerRecoverySeconds(255U) == 3600U);
  assert(nextPowerRecoveryAttempt(255U) == 2U);
  assert(useAutomaticWifiRecovery(true, true, false));
  assert(!useAutomaticWifiRecovery(false, true, false));  // pairing still has portal
  assert(!useAutomaticWifiRecovery(true, false, false));  // manual/cold boot recovery
  assert(!useAutomaticWifiRecovery(true, true, true));    // explicit service request

  MaxAwakeRecoveryState maxAwakeRecovery = {};
  assert(maxAwakeRecoveryCount(maxAwakeRecovery) == 0U);
  assert(!shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  assert(recordMaxAwakeTimeout(maxAwakeRecovery) == 1U);
  assert(recordMaxAwakeTimeout(maxAwakeRecovery) == 2U);
  assert(!shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  assert(recordMaxAwakeTimeout(maxAwakeRecovery) == kMaxAwakeRecoveryThreshold);
  assert(shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  assert(maxAwakeSafeSleepSeconds(maxAwakeRecovery) == kMaxAwakeSafeSleepFirstSeconds);
  markMaxAwakeSafeSleepCompleted(maxAwakeRecovery);
  assert(!shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  assert(recordMaxAwakeTimeout(maxAwakeRecovery) == 4U);
  assert(shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  assert(maxAwakeSafeSleepSeconds(maxAwakeRecovery) == kMaxAwakeSafeSleepSecondSeconds);
  markMaxAwakeSafeSleepCompleted(maxAwakeRecovery);
  assert(!shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  assert(recordMaxAwakeTimeout(maxAwakeRecovery) == kMaxAwakeRecoveryMaximum);
  assert(shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  assert(maxAwakeSafeSleepSeconds(maxAwakeRecovery) == kMaxAwakeSafeSleepDailySeconds);
  markMaxAwakeSafeSleepCompleted(maxAwakeRecovery);
  assert(!shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  assert(recordMaxAwakeTimeout(maxAwakeRecovery) == kMaxAwakeRecoveryMaximum);
  assert(shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  maxAwakeRecovery.consecutiveTimeoutsInverse = 0U;
  assert(maxAwakeRecoveryCount(maxAwakeRecovery) == kMaxAwakeRecoveryMaximum);
  assert(shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  assert(maxAwakeSafeSleepSeconds(maxAwakeRecovery) == kMaxAwakeSafeSleepDailySeconds);
  markMaxAwakeSafeSleepCompleted(maxAwakeRecovery);
  assert(validMaxAwakeRecoveryState(maxAwakeRecovery));
  assert(!shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  resetMaxAwakeRecoveryState(maxAwakeRecovery);
  assert(maxAwakeRecoveryCount(maxAwakeRecovery) == 0U);
  assert(recordMaxAwakeSupervisorFailure(maxAwakeRecovery) == kMaxAwakeRecoveryThreshold);
  assert(shouldEnterMaxAwakeSafeSleep(maxAwakeRecovery));
  markMaxAwakeSafeSleepCompleted(maxAwakeRecovery);
  assert(recordMaxAwakeSupervisorFailure(maxAwakeRecovery) == 4U);
  static_assert(kMaxAwakeSafeSleepFirstSeconds == 3600ULL);
  static_assert(kMaxAwakeSafeSleepSecondSeconds == 21600ULL);
  static_assert(kMaxAwakeSafeSleepDailySeconds == 86400ULL);

  static_assert(kPhotoPainterWidth == 800);
  static_assert(kPhotoPainterHeight == 480);
  static_assert(kPhotoPainterFrameBytes == 192000);

#if DEVICE_PROFILE == DEVICE_PROFILE_WAVESHARE_PHOTOPAINTER
  assert(kBoardConfig.profile == DeviceProfile::WavesharePhotoPainter);
  assert(kBoardConfig.display.dc == 8);
  assert(kBoardConfig.sd.cs == 38);
  assert(kBoardConfig.buttons.factoryReset == kNoPin);
  assert(kBoardConfig.buttons.boot == 0);
  assert(kBoardConfig.buttons.user == 4);
  assert(kBoardConfig.buttons.userActiveLow);
  assert(kBoardConfig.buttons.power == 5);
  assert(gpioWakeMask(kBoardConfig.buttons.user) == (1ULL << 4U));
  assert(ext1WakeStatusContainsUserButton(1ULL << 4U, kBoardConfig.buttons.user));
  assert(!ext1WakeStatusContainsUserButton(1ULL << 5U, kBoardConfig.buttons.user));
  assert(!ext1WakeStatusContainsUserButton(0ULL, kBoardConfig.buttons.user));
  assert(!shouldForceNetworkRefresh(0U));
  assert(!shouldRequestRecoveryService(0U));
  assert(!shouldForceNetworkRefresh(1199U));
  assert(!shouldRequestRecoveryService(1199U));
  assert(shouldForceNetworkRefresh(1200U));
  assert(!shouldRequestRecoveryService(1200U));
  assert(shouldForceNetworkRefresh(3999U));
  assert(!shouldRequestRecoveryService(3999U));
  assert(shouldForceNetworkRefresh(4000U));
  assert(shouldRequestRecoveryService(4000U));
  assert(shouldForceNetworkRefresh(5000U));
  assert(shouldRequestRecoveryService(5000U));
  assert(kBoardConfig.requiredFlashBytes == 16U * 1024U * 1024U);
  assert(kBoardConfig.requiredPsramBytes == 8U * 1024U * 1024U);
#else
  assert(kBoardConfig.profile == DeviceProfile::ExistingDefault);
  assert(kBoardConfig.display.dc == 12);
  assert(kBoardConfig.sd.cs == kNoPin);
#endif

  const uint8_t crcSample[] = {'1', '2', '3', '4', '5', '6', '7', '8', '9'};
  assert(crc32(crcSample, sizeof(crcSample)) == 0xCBF43926UL);
  const uint8_t shtcSample[] = {0xBE, 0xEF};
  assert(shtc3Crc8(shtcSample, sizeof(shtcSample)) == 0x92);

  assert(nativeColorFromIndexed4(0) == 0);
  assert(nativeColorFromIndexed4(2) == 6);
  assert(nativeColorFromIndexed4(3) == 5);
  assert(nativeColorFromIndexed4(4) == 3);
  assert(nativeColorFromIndexed4(5) == 2);
  assert(nativeColorFromIndexed4(6) == 0xFF);
  assert(nativeColorFrom2bpp(0) == 0);
  assert(nativeColorFrom2bpp(1) == 1);
  assert(nativeColorFrom2bpp(2) == 3);
  assert(nativeColorFrom2bpp(3) == 2);

  std::vector<uint8_t> wire(kPhotoPainterFrameBytes, 0x11);
  assert(writePacked4(wire.data(), wire.size(), kPayloadWidth, 0, 0, 0));
  assert(writePacked4(wire.data(), wire.size(), kPayloadWidth, 1, 0, 5));
  assert(writePacked4(wire.data(), wire.size(), kPayloadWidth, 2, 0, 2));
  assert(writePacked4(
    wire.data(), wire.size(), kPayloadWidth, kPayloadWidth - 1,
    kPayloadHeight - 1, 4));
  std::vector<uint8_t> nativeFrame(kPhotoPainterFrameBytes, 0);
  assert(convertWireFrameToNative(
    wire.data(), wire.size(), true, DisplayRotation::Rotate0,
    nativeFrame.data(), nativeFrame.size()));
  assert(nativePixel(nativeFrame, 799, 0) == 0);
  assert(nativePixel(nativeFrame, 799, 1) == 2);
  assert(nativePixel(nativeFrame, 799, 2) == 6);
  assert(nativePixel(nativeFrame, 0, 479) == 3);

  bool invalidLogicalPalette = false;
  std::vector<uint8_t> invalidPaletteWire(kPhotoPainterFrameBytes, 0x11);
  invalidPaletteWire[0] = 0x61;
  assert(!convertWireFrameToNative(
    invalidPaletteWire.data(), invalidPaletteWire.size(), true,
    DisplayRotation::Rotate0, nativeFrame.data(), nativeFrame.size(),
    &invalidLogicalPalette));
  assert(invalidLogicalPalette);
  invalidPaletteWire[0] = 0xF1;
  invalidLogicalPalette = false;
  assert(!convertWireFrameToNative(
    invalidPaletteWire.data(), invalidPaletteWire.size(), true,
    DisplayRotation::Rotate0, nativeFrame.data(), nativeFrame.size(),
    &invalidLogicalPalette));
  assert(invalidLogicalPalette);

  assert(convertWireFrameToNative(
    wire.data(), wire.size(), true, DisplayRotation::Rotate180,
    nativeFrame.data(), nativeFrame.size()));
  assert(nativePixel(nativeFrame, 0, 479) == 0);
  assert(nativePixel(nativeFrame, 799, 0) == 3);

  const char* sourceSha = "01234567abcdef0123456789abcdef0123456789abcdef0123456789abcdef01";
  const char* changedSha = "01234567abcdef0123456789abcdef0123456789abcdef0123456789abcdef02";
  assert(isSha256Hex(sourceSha));
  assert(!isSha256Hex("01234567"));
  assert(!isSha256Hex("z1234567abcdef0123456789abcdef0123456789abcdef0123456789abcdef01"));
  const uint32_t sourceHash = sourceHash32(sourceSha);
  assert(sourceHash != 0);
  assert(sourceHash != sourceHash32(changedSha));
  CacheHeader header = makeCacheHeader(
    sourceHash, DisplayRotation::Rotate180, nativeFrame.data(), nativeFrame.size());
  assert(validateCache(
    header, sourceHash, DisplayRotation::Rotate180,
    nativeFrame.data(), nativeFrame.size()) == CacheValidation::Valid);
  nativeFrame[100] ^= 0x01;
  assert(validateCache(
    header, sourceHash, DisplayRotation::Rotate180,
    nativeFrame.data(), nativeFrame.size()) == CacheValidation::BadCrc);
  assert(validateCache(
    header, sourceHash, DisplayRotation::Rotate0,
    nativeFrame.data(), nativeFrame.size()) == CacheValidation::BadRotation);

  CacheHeaderV2 headerV2 = makeCacheHeaderV2(
    sourceSha, DisplayRotation::Rotate180, nativeFrame.data(), nativeFrame.size());
  assert(validateCacheV2(
    headerV2, sourceSha, DisplayRotation::Rotate180,
    nativeFrame.data(), nativeFrame.size()) == CacheValidation::Valid);
  assert(validateCacheV2(
    headerV2, changedSha, DisplayRotation::Rotate180,
    nativeFrame.data(), nativeFrame.size()) == CacheValidation::BadSource);
  assert(sha256HexToBytes(sourceSha, headerV2.sourceSha256, kSha256Bytes));
  static_assert(sizeof(FormalFrameHeader) == 54);
  FormalFrameHeader formal = makeFormalFrameHeader(
    sourceSha, DisplayRotation::Rotate180, nativeFrame.data(), nativeFrame.size());
  assert(validateFormalFrameHeader(
    formal, sourceSha, DisplayRotation::Rotate180,
    nativeFrame.data(), nativeFrame.size()) == CacheValidation::Valid);
  assert(validateFormalFrameHeader(
    formal, changedSha, DisplayRotation::Rotate180,
    nativeFrame.data(), nativeFrame.size()) == CacheValidation::BadSource);

  const OfflineSlot slots[] = {{8, 0}, {12, 0}, {16, 0}, {20, 0}};
  assert(validateOfflineSlots(slots, 4));
  const OfflineSlot unsorted[] = {{12, 0}, {8, 0}};
  assert(!validateOfflineSlots(unsorted, 2));
  const OfflineScheduleContract validSchedule = {
    1,
    "inktime_offline_schedule",
    "2026-08-03",
    "2026-08-03",
    "Asia/Taipei",
    1785686400,
    1785772800,
    1785700000,
    2,
    1,
    0,
    "safe_4c",
    "gdep073e01_6c",
    "check_new",
    4,
    4,
    true,
    true,
    true,
  };
  assert(validOfflineScheduleContract(validSchedule));
  OfflineScheduleContract staleConfig = validSchedule;
  staleConfig.configVersion = 0;
  assert(!validOfflineScheduleContract(staleConfig));
  OfflineScheduleContract wrongDay = validSchedule;
  wrongDay.localDate = "2026-08-02";
  assert(!validOfflineScheduleContract(wrongDay));
  OfflineScheduleContract futureSchedule = validSchedule;
  futureSchedule.targetDate = "2026-08-04";
  assert(!validOfflineScheduleContract(futureSchedule));
  OfflineScheduleContract rotate180 = validSchedule;
  rotate180.rotation = 180;
  assert(validOfflineScheduleContract(rotate180));
  OfflineScheduleContract malformedDate = validSchedule;
  malformedDate.targetDate = "2026-99-99";
  assert(!validOfflineScheduleContract(malformedDate));
  assert(validIsoLocalDate("2024-02-29"));
  assert(validIsoLocalDate("2000-02-29"));
  assert(!validIsoLocalDate("2026-02-29"));
  assert(!validIsoLocalDate("2026-02-30"));
  assert(!validIsoLocalDate("2026-02-31"));
  assert(!validIsoLocalDate("2026-04-31"));
  assert(!validIsoLocalDate("2026-06-31"));
  assert(!validIsoLocalDate("2026-09-31"));
  assert(!validIsoLocalDate("2026-11-31"));
  assert(!validIsoLocalDate("2100-02-29"));
  assert(validIsoLocalDate("2026-12-31"));
  char nextDate[11] = {};
  assert(nextIsoLocalDateValue("2026-12-31", nextDate, sizeof(nextDate)));
  assert(std::strcmp(nextDate, "2027-01-01") == 0);
  OfflineScheduleContract invalidIdentity = validSchedule;
  invalidIdentity.queueIdentityValid = false;
  assert(!validOfflineScheduleContract(invalidIdentity));
  OfflineScheduleContract invalidEpochs = validSchedule;
  invalidEpochs.slotEpochsValid = false;
  assert(!validOfflineScheduleContract(invalidEpochs));
  const OfflineNextScheduleContract validNextSchedule = {
    1,
    "inktime_offline_schedule",
    "2026-08-04",
    "Asia/Taipei",
    1785772800,
    1785859200,
    1785772800,
    1785700000,
    2,
    1,
    180,
    "safe_4c",
    "gdep073e01_6c",
    "local_next",
    2,
    2,
    true,
    true,
    true,
    true,
  };
  assert(validOfflineNextScheduleContract(validNextSchedule));
  OfflineNextScheduleContract alreadyDueNext = validNextSchedule;
  alreadyDueNext.nowEpoch = alreadyDueNext.targetStartEpoch;
  assert(!validOfflineNextScheduleContract(alreadyDueNext));
  OfflineNextScheduleContract wrongBoundary = validNextSchedule;
  wrongBoundary.activeTargetEndEpoch -= 1;
  assert(!validOfflineNextScheduleContract(wrongBoundary));
  const int64_t dueEpochs[] = {2000, 4000};
  assert(scheduleHasDueFormalSlot(dueEpochs, 2, 2000));
  assert(scheduleHasDueFormalSlot(dueEpochs, 2, 2900));
  assert(!scheduleHasDueFormalSlot(dueEpochs, 2, 3001));
  int64_t nextPrefetchEpoch = 0;
  assert(validOfflineNextPrefetchEpoch(100, 200, 400, 2, nextPrefetchEpoch));
  assert(nextPrefetchEpoch == 280);
  assert(!validOfflineNextPrefetchEpoch(300, 200, 400, 2, nextPrefetchEpoch));
  assert(!validOfflineNextPrefetchEpoch(100, 200, 200, 2, nextPrefetchEpoch));
  OfflineWakePlan wakePlan = {};
  assert(buildOfflineWakePlan(100, 200, 400, wakePlan));
  assert(wakePlan.sleepUntilEpoch == 200);
  assert(exactSleepSeconds(200, 200) == 1);
  assert(offlineRetryFallbackSeconds(0) == 15U * 60U);
  assert(offlineRetryFallbackSeconds(1) == 30U * 60U);
  assert(offlineRetryFallbackSeconds(2) == 60U * 60U);
  assert(offlineRetryFallbackSeconds(9) == 60U * 60U);
  assert(validOfflineRetryEpoch(1000, 1001));
  assert(validOfflineRetryEpoch(1000, 2000, 3000));
  assert(!validOfflineRetryEpoch(1000, 3000, 3000));
  assert(!validOfflineRetryEpoch(1000, 4000, 3000));
  assert(!validOfflineRetryEpoch(1000, 1000));
  assert(!validOfflineRetryEpoch(1000, 1000 + static_cast<int64_t>(kOfflineRetryMaximumHorizonSeconds) + 1));
  const OfflineRetryPlan serverRetry = buildOfflineRetryPlan(1000, 2, 2000, 3000);
  assert(serverRetry.sleepUntilEpoch == 2000);
  assert(serverRetry.nextAttempt == 0);
  assert(serverRetry.serverProvided);
  const OfflineRetryPlan crossedServerRetry = buildOfflineRetryPlan(1000, 0, 4000, 3000);
  assert(!crossedServerRetry.serverProvided);
  assert(crossedServerRetry.sleepUntilEpoch < 3000);
  const OfflineRetryPlan fallbackRetry = buildOfflineRetryPlan(1000, 0, 0);
  assert(fallbackRetry.sleepUntilEpoch == 1000 + 15U * 60U);
  assert(fallbackRetry.nextAttempt == 1);
  assert(!fallbackRetry.serverProvided);
  // The response can reach the device one tick before the advertised slot.
  // Falling back to the normal 15–60 minute retry would skip it entirely.
  const uint8_t imminentAttempts[] = {0U, 1U, 2U, 255U};
  const int64_t unusableServerEpochs[] = {-1LL, 0LL, 1001LL, 1900LL};
  for (const uint8_t attempt : imminentAttempts) {
    for (const int64_t serverEpoch : unusableServerEpochs) {
      const OfflineRetryPlan imminentRetry = buildOfflineRetryPlan(1000, attempt, serverEpoch, 1001);
      assert(imminentRetry.sleepUntilEpoch == 1001U && !imminentRetry.serverProvided);
    }
  }
  assert(!validOfflineRetryEpoch(1000, 1001, 1001));
  assert(validStoredOfflineRetryEpoch(1000, 1001, 1001));
  assert(!validStoredOfflineRetryEpoch(1001, 1001, 1001));
  assert(!validStoredOfflineRetryEpoch(1000, 1002, 1002));
  assert(!validStoredOfflineRetryEpoch(1000, 1900, 1001));
  const auto dailyRetry = buildOfflineRetryPlan(7 * 3600, 0, 7 * 3600 + 900, 8 * 3600);
  assert(!offlineRetryWakeDue(dailyRetry.sleepUntilEpoch - 1, dailyRetry.sleepUntilEpoch, 8 * 3600));
  assert(offlineRetryWakeDue(dailyRetry.sleepUntilEpoch, dailyRetry.sleepUntilEpoch, 8 * 3600));
  assert(offlineRetryWakeDue(dailyRetry.sleepUntilEpoch + 20, dailyRetry.sleepUntilEpoch, 8 * 3600));
  assert(!offlineRetryWakeDue(dailyRetry.sleepUntilEpoch + kOfflineRetryFirstSeconds, dailyRetry.sleepUntilEpoch, 0));
  assert(!offlineRetryWakeDue(8 * 3600, 8 * 3600 - 1, 8 * 3600));
  assert(!offlineRetryWakeDue(7 * 3600, 0, 0));
  assert(buildOfflineRetryPlan(1000, 0, 0, 1002).sleepUntilEpoch == 1001U);
  assert(buildOfflineRetryPlan(1000, 2, 0, 1060).sleepUntilEpoch == 1059U);
  assert(buildOfflineRetryPlan(1000, 2, 0, 1061).sleepUntilEpoch == 1001U);
  const OfflineRetryPlan boundedRetry = buildOfflineRetryPlan(1000, 99, -1);
  assert(boundedRetry.sleepUntilEpoch == 1000 + 60U * 60U);
  assert(boundedRetry.nextAttempt == 2);
  const int64_t previewEpochs[] = {1100, 1200, 1300};
  const char* previewShas[] = {"sha-b", "sha-c", "sha-d"};
  int16_t previewCursor = -1;
  previewCursor = nextOfflinePreviewSlot(
    previewEpochs, previewShas, 3, previewCursor, 1000, "");
  assert(previewCursor == 0);
  previewCursor = nextOfflinePreviewSlot(
    previewEpochs, previewShas, 3, previewCursor, 1000, "sha-b");
  assert(previewCursor == 1);
  previewCursor = nextOfflinePreviewSlot(
    previewEpochs, previewShas, 3, previewCursor, 1000, "sha-c");
  assert(previewCursor == 2);
  previewCursor = nextOfflinePreviewSlot(
    previewEpochs, previewShas, 3, previewCursor, 1000, "sha-d");
  assert(previewCursor == 0);
  const char* samePreviewShas[] = {"same", "same", "same"};
  assert(nextOfflinePreviewSlot(previewEpochs, samePreviewShas, 3, -1, 1000, "same") == -1);
  assert(nextOfflinePreviewSlot(previewEpochs, samePreviewShas, 3, 0, 1000, "same") == -1);
  const OfflineDisplayIntent preview = offlineDisplayIntent(true);
  assert(preview.manualPreview);
  assert(!preview.ownsFormalSlot);
  assert(!preview.emitsTerminalAck);
  const OfflineDisplayIntent scheduled = offlineDisplayIntent(false);
  assert(!scheduled.manualPreview);
  assert(scheduled.ownsFormalSlot);
  assert(scheduled.emitsTerminalAck);
  AckJournal journal;
  assert(journal.remember("release-a:slot-08:00"));
  assert(journal.contains("release-a:slot-08:00"));
  assert(journal.size() == 1);

  const NetworkBudget batteryBudget = networkBudget(false);
  const NetworkBudget usbBudget = networkBudget(true);
  assert(batteryBudget.totalConnectMs < usbBudget.totalConnectMs);
  assert(nextConnectAction(true, false, false, 0, false) == ConnectAction::Fast);
  assert(nextConnectAction(true, true, false, 4000, false) == ConnectAction::Fallback);
  assert(nextConnectAction(true, true, true, 12000, false) == ConnectAction::Sleep);
  assert(!kSpectraCapabilities.supportsPartialRefresh);
  assert(kSpectraCapabilities.requiresFullRefresh);
  assert(!shouldRefresh(false, true, 999999));
  assert(shouldRefresh(true, true, 0));
  const uint8_t oldBssid[6] = {1, 2, 3, 4, 5, 6};
  const uint8_t sameBssid[6] = {1, 2, 3, 4, 5, 6};
  assert(!connectionHintChanged(true, 6, 6, oldBssid, sameBssid));

  return 0;
}
