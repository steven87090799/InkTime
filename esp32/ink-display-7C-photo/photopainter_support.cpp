#include "photopainter_support.h"

#if INKTIME_PHOTOPAINTER_ENABLED

#include <Arduino.h>
#include <ArduinoJson.h>
#include <FS.h>
#include <FFat.h>
#include <Wire.h>
#include <driver/gpio.h>
#include <driver/rtc_io.h>
#include <esp_heap_caps.h>
#include <esp_sleep.h>
#include <esp_partition.h>
#include <new>
#include <sys/time.h>

#include "photopainter_core.h"
#include "photopainter_wake_core.h"
#include "power_manager.h"
#include "photopainter_sensor_power.h"
#include "firmware_observability.h"
#include "spectra6_73.h"

#ifndef INKTIME_DEBUG_LOG
#define INKTIME_DEBUG_LOG 0
#endif

namespace inktime {

// PhotoPainter Rev2.0 schematic: TG28 UP1 is at 0x34 and ALDO4 feeds EPD_VCC.
// Only EPD REG95[4:0]/REG90[3] may be written. ALDO3 / Audio_VCC stays powered.
constexpr uint8_t kPhotoPainterPmicAddress = 0x34;
constexpr uint8_t kTg28Status1 = 0x00;
constexpr uint8_t kTg28Status2 = 0x01;
constexpr uint8_t kTg28BatteryVoltageHigh = 0x34;
constexpr uint8_t kTg28LdoEnable0 = 0x90;
constexpr uint8_t kTg28Aldo4Voltage = 0x95;
constexpr uint8_t kTg28BatteryPercent = 0xA4;
constexpr uint8_t kTg28Aldo4EnableMask = 1U << 3U;
constexpr uint8_t kTg28AldoVoltageMask = 0x1FU;
constexpr uint8_t kTg28Aldo4_3300mV = 0x1CU;
constexpr uint32_t kTg28Aldo4SettleMs = 10U;
constexpr uint32_t kTg28Aldo4ColdStartSettleMs = 500U;
constexpr uint32_t kEpdPostInitSettleMs = 3000U;
constexpr gpio_num_t kPhotoPainterPowerLed = GPIO_NUM_45;
constexpr gpio_num_t kPhotoPainterActivityLed = GPIO_NUM_42;
constexpr uint8_t kPcf85063Address = 0x51;
constexpr size_t kIoChunkSize = 4096;
constexpr uint32_t kI2cTimeoutMs = 50;
constexpr uint8_t kI2cMaximumAttempts = 3U;
constexpr uint32_t kI2cRetryDelayMs = 2U;
constexpr uint64_t kFormalFrameStorageReserveBytes = 1536ULL * 1024ULL;
constexpr size_t kFormalFrameRecordBytes =
    sizeof(FormalFrameHeader) + kPhotoPainterFrameBytes;
constexpr uint64_t kFormalFrameFreeSpaceFloorBytes =
    kFormalFrameStorageReserveBytes + kFormalFrameRecordBytes;
constexpr size_t kFormalFrameMaximumFiles = 40U;
constexpr uint8_t kFormalFrameGcMaxDeletesPerWake = 4U;
constexpr uint8_t kFormalFrameGcMaxScansPerWake = 64U;
constexpr size_t kFormalFrameReferenceLimit = 80U;

namespace {

size_t countFormalFrameFiles();

// Only a completely erased partition is evidence of first initialization.
// Missing NVS markers alone must never authorize destroying an existing FAT.
bool storagePartitionErased() {
  const esp_partition_t* partition = esp_partition_find_first(
    ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_DATA_FAT, "fat");
  // App-only updates do not change the partition table. Never initialize an
  // unknown layout, even when its FAT area appears blank.
  const esp_partition_t* nvs = esp_partition_find_first(
    ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_DATA_NVS, "nvs");
  if (partition == nullptr || partition->address != 0x690000U || partition->size != 0x970000U
      || nvs == nullptr || nvs->address != 0x610000U || nvs->size != 0x80000U) return false;
  uint8_t bytes[4096];
  for (size_t offset = 0; offset < partition->size; offset += sizeof(bytes)) {
    const size_t remaining = static_cast<size_t>(partition->size) - offset;
    const size_t length = min(sizeof(bytes), remaining);
    if (esp_partition_read(partition, offset, bytes, length) != ESP_OK) return false;
    for (size_t index = 0; index < length; ++index) {
      if (bytes[index] != 0xff) return false;
    }
    yield();
  }
  return true;
}

// A reset can leave the only committed copy in .bak. Restore it before a
// new transaction is allowed to remove that backup.
bool restoreStorageBackup(const char* finalPath, const char* backupPath) {
  return FFat.exists(finalPath) || !FFat.exists(backupPath)
      || FFat.rename(backupPath, finalPath);
}

}  // namespace

const uint8_t kBlankGlyph[5] = {0, 0, 0, 0, 0};
const uint8_t kFontDigits[10][5] = {
  {0x3E,0x51,0x49,0x45,0x3E}, {0x00,0x42,0x7F,0x40,0x00},
  {0x62,0x51,0x49,0x49,0x46}, {0x22,0x49,0x49,0x49,0x36},
  {0x18,0x14,0x12,0x7F,0x10}, {0x2F,0x49,0x49,0x49,0x31},
  {0x3E,0x49,0x49,0x49,0x32}, {0x01,0x71,0x09,0x05,0x03},
  {0x36,0x49,0x49,0x49,0x36}, {0x26,0x49,0x49,0x49,0x3E},
};
const uint8_t kFontUpper[26][5] = {
  {0x7E,0x11,0x11,0x11,0x7E}, {0x7F,0x49,0x49,0x49,0x36},
  {0x3E,0x41,0x41,0x41,0x22}, {0x7F,0x41,0x41,0x22,0x1C},
  {0x7F,0x49,0x49,0x49,0x41}, {0x7F,0x09,0x09,0x09,0x01},
  {0x3E,0x41,0x49,0x49,0x7A}, {0x7F,0x08,0x08,0x08,0x7F},
  {0x00,0x41,0x7F,0x41,0x00}, {0x20,0x40,0x41,0x3F,0x01},
  {0x7F,0x08,0x14,0x22,0x41}, {0x7F,0x40,0x40,0x40,0x40},
  {0x7F,0x02,0x0C,0x02,0x7F}, {0x7F,0x04,0x08,0x10,0x7F},
  {0x3E,0x41,0x41,0x41,0x3E}, {0x7F,0x09,0x09,0x09,0x06},
  {0x3E,0x41,0x51,0x21,0x5E}, {0x7F,0x09,0x19,0x29,0x46},
  {0x46,0x49,0x49,0x49,0x31}, {0x01,0x01,0x7F,0x01,0x01},
  {0x3F,0x40,0x40,0x40,0x3F}, {0x1F,0x20,0x40,0x20,0x1F},
  {0x3F,0x40,0x38,0x40,0x3F}, {0x63,0x14,0x08,0x14,0x63},
  {0x07,0x08,0x70,0x08,0x07}, {0x61,0x51,0x49,0x45,0x43},
};

const uint8_t* pairingGlyph(char value) {
  if (value >= '0' && value <= '9') return kFontDigits[value - '0'];
  if (value >= 'A' && value <= 'Z') return kFontUpper[value - 'A'];
  static const uint8_t colon[5] = {0x00,0x36,0x36,0x00,0x00};
  static const uint8_t dash[5] = {0x08,0x08,0x08,0x08,0x08};
  static const uint8_t slash[5] = {0x02,0x04,0x08,0x10,0x20};
  static const uint8_t dot[5] = {0x00,0x00,0x60,0x60,0x00};
  if (value == ':') return colon;
  if (value == '-') return dash;
  if (value == '/') return slash;
  if (value == '.') return dot;
  return kBlankGlyph;
}

void drawPairingText(uint8_t* frame, size_t length, int x, int y, const String& raw, uint8_t scale) {
  String text = raw;
  text.toUpperCase();
  for (size_t index = 0; index < text.length(); ++index) {
    const uint8_t* glyph = pairingGlyph(text[index]);
    const int origin = x + static_cast<int>(index) * static_cast<int>(6U * scale);
    if (origin + static_cast<int>(5U * scale) >= static_cast<int>(kPhotoPainterWidth)) break;
    for (uint8_t column = 0; column < 5; ++column) {
      for (uint8_t row = 0; row < 7; ++row) {
        if ((glyph[column] & (1U << row)) == 0) continue;
        for (uint8_t dx = 0; dx < scale; ++dx) {
          for (uint8_t dy = 0; dy < scale; ++dy) {
            writePacked4(frame, length, kPhotoPainterWidth,
              static_cast<uint16_t>(origin + column * scale + dx),
              static_cast<uint16_t>(y + row * scale + dy), 0);
          }
        }
      }
    }
  }
}

#if INKTIME_DEBUG_LOG
#define PP_LOG(...) Serial.printf(__VA_ARGS__)
#else
#define PP_LOG(...) do { } while (0)
#endif

void setBoardIndicator(gpio_num_t pin, bool enabled) {
  // Rev2.0 PWR/ACT LEDs are active-low and independent of GPIO5 PWR.
  (void)gpio_set_level(pin, enabled ? 0 : 1);
}

bool waitForSecondUserButtonClick(int8_t pin) {
  const uint32_t windowStartedMs = millis();
  while (millis() - windowStartedMs < kUserButtonDoubleClickWindowMs) {
    if (digitalRead(pin) != LOW) {
      delay(10);
      continue;
    }
    delay(kUserButtonDebounceMs);
    if (digitalRead(pin) != LOW) continue;
    const uint32_t releaseStartedMs = millis();
    while (digitalRead(pin) == LOW
           && millis() - releaseStartedMs < kForceNetworkRefreshHoldMs) {
      delay(10);
    }
    return digitalRead(pin) != LOW;
  }
  return false;
}

void configureBoardIndicators() {
  gpio_config_t outputs = {};
  outputs.intr_type = GPIO_INTR_DISABLE;
  outputs.mode = GPIO_MODE_OUTPUT;
  outputs.pin_bit_mask = (1ULL << kPhotoPainterPowerLed)
      | (1ULL << kPhotoPainterActivityLed);
  outputs.pull_down_en = GPIO_PULLDOWN_DISABLE;
  outputs.pull_up_en = GPIO_PULLUP_ENABLE;
  if (gpio_config(&outputs) != ESP_OK) return;
  setBoardIndicator(kPhotoPainterActivityLed, false);
  setBoardIndicator(kPhotoPainterPowerLed, true);
}

bool holdEpdPinsForColdBoot(const BoardConfig& board) {
  // Waveshare's working runtime establishes the EPD bus and reset state from
  // its global ePaperPort constructor, before setup() and PMIC probing.  SPI3
  // already owns SCK/MOSI at this point, so only configure the three discrete
  // control outputs here.  Reconfiguring SCK/MOSI as ordinary GPIO after
  // spi_bus_initialize() would detach or override the working pin matrix.
  // GPIO5 PWR and GPIO21 PMIC IRQ remain untouched.
  gpio_config_t outputs = {};
  outputs.intr_type = GPIO_INTR_DISABLE;
  outputs.mode = GPIO_MODE_OUTPUT;
  outputs.pin_bit_mask = (1ULL << board.display.spi.cs)
      | (1ULL << board.display.dc)
      | (1ULL << board.display.reset);
  outputs.pull_down_en = GPIO_PULLDOWN_DISABLE;
  outputs.pull_up_en = GPIO_PULLUP_ENABLE;
  if (gpio_config(&outputs) != ESP_OK) return false;
  gpio_set_level(static_cast<gpio_num_t>(board.display.spi.cs), 1);
  gpio_set_level(static_cast<gpio_num_t>(board.display.dc), 0);
  gpio_set_level(static_cast<gpio_num_t>(board.display.reset), 1);

  gpio_config_t busy = {};
  busy.intr_type = GPIO_INTR_DISABLE;
  busy.mode = GPIO_MODE_INPUT;
  busy.pin_bit_mask = 1ULL << board.display.busy;
  busy.pull_down_en = GPIO_PULLDOWN_DISABLE;
  busy.pull_up_en = GPIO_PULLUP_ENABLE;
  return gpio_config(&busy) == ESP_OK;
}

struct I2cRetryTelemetry {
  uint32_t retry_count = 0;
  uint32_t bus_reset_count = 0;
  uint32_t fail_closed_count = 0;
};

bool recoverI2cBusLines(const I2cConfig& config) {
  if (config.sda == kNoPin || config.scl == kNoPin) return false;
  if (gpio_reset_pin(static_cast<gpio_num_t>(config.sda)) != ESP_OK
      || gpio_reset_pin(static_cast<gpio_num_t>(config.scl)) != ESP_OK) {
    return false;
  }
  pinMode(config.sda, INPUT_PULLUP);
  pinMode(config.scl, INPUT_PULLUP);
  delayMicroseconds(10);
  if (digitalRead(config.scl) == LOW) return false;

  // A reset can interrupt a slave between data bits and leave SDA asserted.
  // Clock at most one byte plus ACK using open-drain lows, then emit STOP.
  pinMode(config.scl, OUTPUT_OPEN_DRAIN);
  digitalWrite(config.scl, HIGH);
  for (uint8_t pulse = 0; pulse < 9U && digitalRead(config.sda) == LOW; ++pulse) {
    digitalWrite(config.scl, LOW);
    delayMicroseconds(5);
    digitalWrite(config.scl, HIGH);
    delayMicroseconds(5);
  }
  if (digitalRead(config.scl) == LOW) {
    pinMode(config.scl, INPUT_PULLUP);
    return false;
  }

  pinMode(config.sda, OUTPUT_OPEN_DRAIN);
  digitalWrite(config.sda, LOW);
  delayMicroseconds(5);
  digitalWrite(config.scl, HIGH);
  delayMicroseconds(5);
  digitalWrite(config.sda, HIGH);
  delayMicroseconds(5);
  pinMode(config.sda, INPUT_PULLUP);
  pinMode(config.scl, INPUT_PULLUP);
  return digitalRead(config.sda) == HIGH && digitalRead(config.scl) == HIGH;
}

class BoundedI2cBus final {
 public:
  BoundedI2cBus(TwoWire& wire, const I2cConfig& config, I2cRetryTelemetry& telemetry)
      : wire_(wire), config_(config), telemetry_(telemetry) {}

  bool probe(uint8_t address) {
    return run(true, [&]() {
      wire_.beginTransmission(address);
      return wire_.endTransmission() == 0;
    });
  }

  bool writeCommand(uint8_t address, uint16_t command, bool replaySafe) {
    return run(replaySafe, [&]() {
      wire_.beginTransmission(address);
      if (wire_.write(static_cast<uint8_t>(command >> 8U)) != 1U
          || wire_.write(static_cast<uint8_t>(command & 0xFFU)) != 1U) {
        return false;
      }
      return wire_.endTransmission() == 0;
    });
  }

  bool readRegister(
    uint8_t address,
    uint8_t reg,
    uint8_t* data,
    size_t length
  ) {
    if (data == nullptr || length == 0 || length > 32) return false;
    return run(true, [&]() {
      wire_.beginTransmission(address);
      if (wire_.write(reg) != 1U || wire_.endTransmission(false) != 0) return false;
      const size_t received = wire_.requestFrom(address, static_cast<uint8_t>(length), true);
      if (received != length) return false;
      for (size_t index = 0; index < length; ++index) {
        if (!wire_.available()) return false;
        data[index] = static_cast<uint8_t>(wire_.read());
      }
      return true;
    });
  }

  bool readBytes(uint8_t address, uint8_t* data, size_t length) {
    if (data == nullptr || length == 0 || length > 32) return false;
    return run(true, [&]() {
      const size_t received = wire_.requestFrom(address, static_cast<uint8_t>(length), true);
      if (received != length) return false;
      for (size_t index = 0; index < length; ++index) {
        if (!wire_.available()) return false;
        data[index] = static_cast<uint8_t>(wire_.read());
      }
      return true;
    });
  }

  bool writeRegisters(
    uint8_t address,
    uint8_t firstRegister,
    const uint8_t* data,
    size_t length,
    bool replaySafe
  ) {
    if (data == nullptr || length == 0 || length > 24) return false;
    return run(replaySafe, [&]() {
      wire_.beginTransmission(address);
      if (wire_.write(firstRegister) != 1U || wire_.write(data, length) != length) {
        return false;
      }
      return wire_.endTransmission() == 0;
    });
  }

 private:
  static void increment(uint32_t& value) {
    if (value < UINT32_MAX) ++value;
  }

  template <typename Operation>
  bool run(bool replaySafe, Operation operation) {
    for (uint8_t attempt = 0; attempt < kI2cMaximumAttempts; ++attempt) {
      if (operation()) return true;
      if (!replaySafe || attempt + 1U >= kI2cMaximumAttempts) {
        increment(telemetry_.fail_closed_count);
        return false;
      }
      increment(telemetry_.retry_count);
      if (attempt == 0U) {
        delay(kI2cRetryDelayMs);
      } else {
        // Reset/re-init is deliberately allowed only once, between attempts 2 and 3.
        increment(telemetry_.bus_reset_count);
        if (!resetBus()) {
          increment(telemetry_.fail_closed_count);
          return false;
        }
      }
    }
    increment(telemetry_.fail_closed_count);
    return false;
  }

  bool resetBus() {
    wire_.end();
    delay(kI2cRetryDelayMs);
    if (!recoverI2cBusLines(config_)) return false;
    const bool ready = wire_.begin(config_.sda, config_.scl, config_.clockHz);
    if (ready) wire_.setTimeOut(kI2cTimeoutMs);
    return ready;
  }

  TwoWire& wire_;
  const I2cConfig& config_;
  I2cRetryTelemetry& telemetry_;
};

uint8_t toBcd(uint8_t value) {
  return static_cast<uint8_t>(((value / 10U) << 4U) | (value % 10U));
}

uint8_t fromBcd(uint8_t value) {
  return static_cast<uint8_t>((value >> 4U) * 10U + (value & 0x0FU));
}

int64_t daysFromCivil(int year, unsigned month, unsigned day) {
  year -= month <= 2;
  const int era = (year >= 0 ? year : year - 399) / 400;
  const unsigned yearOfEra = static_cast<unsigned>(year - era * 400);
  const unsigned adjustedMonth = month > 2 ? month - 3U : month + 9U;
  const unsigned dayOfYear = (153U * adjustedMonth + 2U) / 5U
                           + day - 1U;
  const unsigned dayOfEra = yearOfEra * 365U + yearOfEra / 4U - yearOfEra / 100U
                          + dayOfYear;
  return static_cast<int64_t>(era) * 146097 + static_cast<int64_t>(dayOfEra) - 719468;
}

class ProbePowerManager final : public PowerManager {
 public:
  explicit ProbePowerManager(BoundedI2cBus& bus) : bus_(bus) {}

  bool begin() override {
    type_ = PmicType::None;
    uint8_t ldoState = 0;
    uint8_t aldo4Voltage = 0;
    if (!bus_.probe(kPhotoPainterPmicAddress)) return false;
    if (!bus_.readRegister(kPhotoPainterPmicAddress, kTg28LdoEnable0, &ldoState, 1)
        || !bus_.readRegister(
          kPhotoPainterPmicAddress, kTg28Aldo4Voltage, &aldo4Voltage, 1)) {
      type_ = PmicType::Unknown;
      return false;
    }
    if ((ldoState & (1U << 2U)) == 0U) {
      type_ = PmicType::Unknown;
      lastError_ = "PMIC-ALDO3-OFF";
      return false;
    }
    // Rev2.0 identifies UP1 as TG28. Do not use the AXP2101-only 0x03 chip-ID
    // test: TG28 does not document that register, while 0x90/0x95 are defined.
    type_ = PmicType::TG28;
    refreshMeasurements();
    return true;
  }

  bool prepareDisplayPower() {
    lastError_ = "";
    if (type_ != PmicType::TG28) {
      lastError_ = "PMIC-TG28-NOT-READY";
      return false;
    }
    uint8_t voltage = 0;
    if (!bus_.readRegister(
          kPhotoPainterPmicAddress, kTg28Aldo4Voltage, &voltage, 1)) {
      lastError_ = "PMIC-EPD-VOLTAGE-READ";
      return false;
    }
    const uint8_t voltage3300 = static_cast<uint8_t>(
      (voltage & static_cast<uint8_t>(~kTg28AldoVoltageMask))
      | kTg28Aldo4_3300mV
    );
    if (voltage3300 != voltage
        && !bus_.writeRegisters(
          kPhotoPainterPmicAddress,
          kTg28Aldo4Voltage,
          &voltage3300,
          1,
          true)) {
      lastError_ = "PMIC-EPD-VOLTAGE-WRITE";
      return false;
    }
    uint8_t voltageReadback = 0;
    if (!bus_.readRegister(
          kPhotoPainterPmicAddress, kTg28Aldo4Voltage, &voltageReadback, 1)
        || (voltageReadback & kTg28AldoVoltageMask) != kTg28Aldo4_3300mV) {
      lastError_ = "PMIC-EPD-VOLTAGE-READBACK";
      return false;
    }

    uint8_t ldoState = 0;
    if (!bus_.readRegister(
          kPhotoPainterPmicAddress, kTg28LdoEnable0, &ldoState, 1)) {
      lastError_ = "PMIC-EPD-ENABLE-READ";
      return false;
    }
    const bool aldo4AlreadyEnabled = (ldoState & kTg28Aldo4EnableMask) != 0U;
    const uint8_t enabledState = ldoState | kTg28Aldo4EnableMask;
    if (enabledState != ldoState
        && !bus_.writeRegisters(
          kPhotoPainterPmicAddress,
          kTg28LdoEnable0,
          &enabledState,
          1,
          true)) {
      lastError_ = "PMIC-EPD-ENABLE-WRITE";
      return false;
    }
    uint8_t enableReadback = 0;
    if (!bus_.readRegister(
          kPhotoPainterPmicAddress, kTg28LdoEnable0, &enableReadback, 1)
        || (enableReadback & kTg28Aldo4EnableMask) == 0U) {
      lastError_ = "PMIC-EPD-ENABLE-READBACK";
      return false;
    }
    // When ALDO4 was already on, retain the existing official runtime path.
    // A true PMIC cold start needs a longer bounded interval with RESET high;
    // 10 ms only covered register settling, not the panel controller startup.
    delay(aldo4AlreadyEnabled ? kTg28Aldo4SettleMs : kTg28Aldo4ColdStartSettleMs);
    return true;
  }

  const char* lastError() const { return lastError_; }

  void refreshMeasurements() override {
    powerSourceState_ = PowerSourceState::Unknown;
    batteryPresent_ = false;
    charging_ = false;
    chargeState_ = ChargeState::Unknown;
    batteryMillivolts_ = 0;
    batteryPercent_ = -1;
    if (type_ != PmicType::TG28) return;
    uint8_t status1 = 0;
    if (!bus_.readRegister(kPhotoPainterPmicAddress, kTg28Status1, &status1, 1)) return;
    const bool batteryConnected = (status1 & (1U << 3U)) != 0;
    const bool vbusGood = (status1 & (1U << 5U)) != 0;
    batteryPresent_ = batteryConnected;
    powerSourceState_ = vbusGood
        ? PowerSourceState::Usb
        : PowerSourceState::Battery;
    uint8_t status2 = 0;
    if (bus_.readRegister(kPhotoPainterPmicAddress, kTg28Status2, &status2, 1)) {
      charging_ = ((status2 >> 5U) & 0x03U) == 0x01U;
      switch (status2 & 0x07U) {
        case 0x00U: chargeState_ = ChargeState::Trickle; break;
        case 0x01U: chargeState_ = ChargeState::PreCharge; break;
        case 0x02U: chargeState_ = ChargeState::ConstantCurrent; break;
        case 0x03U: chargeState_ = ChargeState::ConstantVoltage; break;
        case 0x04U: chargeState_ = ChargeState::Done; break;
        case 0x05U: chargeState_ = ChargeState::NotCharging; break;
        default: chargeState_ = ChargeState::Unknown; break;
      }
    }
    if (!batteryConnected) return;
    uint8_t voltage[2] = {0, 0};
    if (bus_.readRegister(
          kPhotoPainterPmicAddress, kTg28BatteryVoltageHigh, voltage, 2)) {
      batteryMillivolts_ = static_cast<uint16_t>((voltage[0] & 0x1FU) << 8U)
                         | voltage[1];
    }
    uint8_t percent = 0;
    if (bus_.readRegister(kPhotoPainterPmicAddress, kTg28BatteryPercent, &percent, 1)
        && percent <= 100) {
      batteryPercent_ = percent;
    }
  }

  PmicType type() const override { return type_; }
  PowerSourceState powerSourceState() const override { return powerSourceState_; }
  bool isUsbConnected() const override {
    return powerSourceState_ == PowerSourceState::Usb;
  }
  bool batteryPresent() const override { return batteryPresent_; }
  bool isCharging() const override { return charging_; }
  ChargeState chargeState() const override { return chargeState_; }
  float batteryVoltage() const override { return batteryMillivolts_ / 1000.0f; }
  int batteryPercent() const override { return batteryPercent_; }
  void prepareForDeepSleep() override {
    // The official runtime keeps ALDO4 available and powers down the EPD
    // controller by command. Do not strand the shared board in an I2C-low
    // state by changing PMIC rails immediately before ESP-only deep sleep.
    // Diagnostic read only: an enabled rail is not a measurement of its load.
    uint8_t rails = 0U;
    if (type_ == PmicType::TG28
        && bus_.readRegister(kPhotoPainterPmicAddress, kTg28LdoEnable0, &rails, 1)) {
      INK_LOG_INFO("sleep_pmic_rails",
        String("reg90=0x") + String(rails, HEX)
          + " audio_aldo3=" + String((rails >> 2U) & 1U)
          + " epd_aldo4=" + String((rails >> 3U) & 1U));
    } else {
      INK_LOG_WARN("sleep_pmic_rails", "unknown; no PMIC power changes attempted");
    }
  }

 private:
  BoundedI2cBus& bus_;
  PmicType type_ = PmicType::None;
  PowerSourceState powerSourceState_ = PowerSourceState::Unknown;
  bool batteryPresent_ = false;
  bool charging_ = false;
  ChargeState chargeState_ = ChargeState::Unknown;
  uint16_t batteryMillivolts_ = 0;
  int batteryPercent_ = -1;
  const char* lastError_ = "";
};

class Shtc3Adapter {
 public:
  explicit Shtc3Adapter(BoundedI2cBus& bus) : bus_(bus) {}

  photopainter_sensor::SleepResult disableMeasurements() {
    return photopainter_sensor::disableMeasurements(
      bus_, [](uint32_t milliseconds) { delay(milliseconds); });
  }

 private:
  BoundedI2cBus& bus_;
};

class Pcf85063Adapter {
 public:
  explicit Pcf85063Adapter(BoundedI2cBus& bus) : bus_(bus) {}

  bool begin() {
    ready_ = bus_.probe(kPcf85063Address);
    return ready_;
  }

  bool writeEpoch(time_t epoch) {
    if (!ready_ || epoch <= 0) return false;
    struct tm utc = {};
    gmtime_r(&epoch, &utc);
    if (utc.tm_year < 100 || utc.tm_year > 199) return false;
    const uint8_t registers[] = {
      toBcd(static_cast<uint8_t>(utc.tm_sec)),
      toBcd(static_cast<uint8_t>(utc.tm_min)),
      toBcd(static_cast<uint8_t>(utc.tm_hour)),
      toBcd(static_cast<uint8_t>(utc.tm_mday)),
      toBcd(static_cast<uint8_t>(utc.tm_wday)),
      toBcd(static_cast<uint8_t>(utc.tm_mon + 1)),
      toBcd(static_cast<uint8_t>(utc.tm_year - 100)),
    };
    // Setting the complete RTC register bank is deterministic; replaying the
    // same value after an I2C transport failure cannot increment or toggle state.
    return bus_.writeRegisters(
      kPcf85063Address, 0x04, registers, sizeof(registers), true);
  }

  bool readEpoch(time_t& epoch) {
    epoch = 0;
    if (!ready_) return false;
    uint8_t registers[7] = {0};
    if (!bus_.readRegister(kPcf85063Address, 0x04, registers, sizeof(registers))
        || (registers[0] & 0x80U) != 0) {
      return false;
    }
    struct tm utc = {};
    const uint8_t masks[] = {0x7F, 0x7F, 0x3F, 0x3F, 0x07, 0x1F, 0xFF};
    for (size_t index = 0; index < sizeof(masks); ++index) {
      const uint8_t value = registers[index] & masks[index];
      if ((value & 15U) > 9U || (value >> 4) > 9U) return false;
    }
    utc.tm_sec = fromBcd(registers[0] & 0x7FU);
    utc.tm_min = fromBcd(registers[1] & 0x7FU);
    utc.tm_hour = fromBcd(registers[2] & 0x3FU);
    utc.tm_mday = fromBcd(registers[3] & 0x3FU);
    utc.tm_mon = fromBcd(registers[5] & 0x1FU) - 1;
    utc.tm_year = fromBcd(registers[6]) + 100;
    if (utc.tm_sec > 59 || utc.tm_min > 59 || utc.tm_hour > 23
        || utc.tm_mday < 1 || utc.tm_mday > 31 || utc.tm_mon < 0 || utc.tm_mon > 11) {
      return false;
    }
    const int year = utc.tm_year + 1900;
    const unsigned month = static_cast<unsigned>(utc.tm_mon + 1);
    const auto monthDays = daysFromCivil(year + (month == 12), month % 12 + 1, 1)
      - daysFromCivil(year, month, 1);
    if (utc.tm_mday > monthDays) return false;
    const int64_t seconds = daysFromCivil(year, month, static_cast<unsigned>(utc.tm_mday))
                          * 86400LL + utc.tm_hour * 3600LL + utc.tm_min * 60LL + utc.tm_sec;
    epoch = static_cast<time_t>(seconds);
    return epoch > 0;
  }

 private:
  BoundedI2cBus& bus_;
  bool ready_ = false;
};

bool makeFormalFramePaths(
  const char* sourceSha256,
  DisplayRotation rotation,
  char* finalPath,
  char* temporaryPath,
  char* backupPath,
  size_t capacity
) {
  if (!isSha256Hex(sourceSha256) || finalPath == nullptr || temporaryPath == nullptr
      || backupPath == nullptr || capacity == 0) {
    return false;
  }
  const unsigned rotationValue = static_cast<unsigned>(rotation);
  const int finalLength = snprintf(
    finalPath, capacity, "/inktime/frames/%s-r%u.itf", sourceSha256, rotationValue);
  const int temporaryLength = snprintf(
    temporaryPath, capacity, "/inktime/frames/%s-r%u.tmp", sourceSha256, rotationValue);
  const int backupLength = snprintf(
    backupPath, capacity, "/inktime/frames/%s-r%u.bak", sourceSha256, rotationValue);
  return finalLength > 0 && temporaryLength > 0 && backupLength > 0
      && static_cast<size_t>(finalLength) < capacity
      && static_cast<size_t>(temporaryLength) < capacity
      && static_cast<size_t>(backupLength) < capacity;
}

bool makeActiveSchedulePaths(
  char* finalPath,
  char* temporaryPath,
  char* backupPath,
  size_t capacity
) {
  if (finalPath == nullptr || temporaryPath == nullptr || backupPath == nullptr || capacity == 0) {
    return false;
  }
  const int finalLength = snprintf(finalPath, capacity, "/inktime/schedule/active.json");
  const int temporaryLength = snprintf(temporaryPath, capacity, "/inktime/schedule/active.tmp");
  const int backupLength = snprintf(backupPath, capacity, "/inktime/schedule/active.bak");
  return finalLength > 0 && temporaryLength > 0 && backupLength > 0
      && static_cast<size_t>(finalLength) < capacity
      && static_cast<size_t>(temporaryLength) < capacity
      && static_cast<size_t>(backupLength) < capacity;
}

bool makeStagedNextSchedulePaths(
  char* finalPath,
  char* temporaryPath,
  char* backupPath,
  size_t capacity
) {
  if (finalPath == nullptr || temporaryPath == nullptr || backupPath == nullptr || capacity == 0) {
    return false;
  }
  const int finalLength = snprintf(finalPath, capacity, "/inktime/schedule/staged_next.json");
  const int temporaryLength = snprintf(temporaryPath, capacity, "/inktime/schedule/staged_next.tmp");
  const int backupLength = snprintf(backupPath, capacity, "/inktime/schedule/staged_next.bak");
  return finalLength > 0 && temporaryLength > 0 && backupLength > 0
      && static_cast<size_t>(finalLength) < capacity
      && static_cast<size_t>(temporaryLength) < capacity
      && static_cast<size_t>(backupLength) < capacity;
}

struct PhotoPainterSupport::Impl {
  explicit Impl(const BoardConfig& board)
      : display(board),
        i2c(Wire, board.i2c, i2cTelemetry),
        power(i2c),
        sensor(i2c),
        rtc(i2c) {}

  Spectra6_73 display;
  I2cRetryTelemetry i2cTelemetry;
  BoundedI2cBus i2c;
  ProbePowerManager power;
  Shtc3Adapter sensor;
  Pcf85063Adapter rtc;
  uint8_t* ioBuffer = nullptr;
};

const char* cacheStatusName(CacheStatus status) {
  switch (status) {
    case CacheStatus::Disabled: return "disabled";
    case CacheStatus::Miss: return "miss";
    case CacheStatus::Hit: return "hit";
    case CacheStatus::Written: return "written";
    case CacheStatus::Invalid: return "invalid";
    case CacheStatus::Error: return "error";
  }
  return "error";
}

PhotoPainterSupport::PhotoPainterSupport(const BoardConfig& board) : board_(board) {
  // The official runtime initializes SPI3 before configuring RESET/BUSY in
  // its global constructor.  Keep this object alive and reuse it for the
  // actual transaction so the cold-boot pin matrix is never torn down.
  earlyEpdTransportReady_ = prepareSpectra6ColdBootTransport(board_);
  earlyEpdPinsReady_ = earlyEpdTransportReady_ && holdEpdPinsForColdBoot(board_);
  configureBoardIndicators();
}

PhotoPainterSupport::~PhotoPainterSupport() {
  if (impl_ != nullptr) {
    if (impl_->ioBuffer != nullptr) heap_caps_free(impl_->ioBuffer);
    delete impl_;
  }
}

bool PhotoPainterSupport::begin() {
  if (impl_ != nullptr) return hardwareReady_;
  if (!earlyEpdTransportReady_ || !earlyEpdPinsReady_) {
    lastError_ = earlyEpdTransportReady_ ? "EPD-EARLY-PINS" : "EPD-EARLY-SPI";
    return false;
  }
  impl_ = new (std::nothrow) Impl(board_);
  if (impl_ == nullptr) {
    lastError_ = "BOARD-MEMORY";
    return false;
  }

  const size_t flashSize = ESP.getFlashChipSize();
  const size_t psramSize = ESP.getPsramSize();
  flashReady_ = board_.requiredFlashBytes == 0 || flashSize >= board_.requiredFlashBytes;
  psramReady_ = psramFound()
      && (board_.requiredPsramBytes == 0 || psramSize >= board_.requiredPsramBytes);
  hardwareReady_ = flashReady_ && psramReady_;
  PP_LOG("[BOARD] profile=%s flash=%u psram=%u ready=%d\n",
         board_.name, flashSize, psramSize, hardwareReady_ ? 1 : 0);

  const esp_sleep_wakeup_cause_t wakeCause = esp_sleep_get_wakeup_cause();
  const uint64_t ext1WakeStatus = wakeCause == ESP_SLEEP_WAKEUP_EXT1
      ? esp_sleep_get_ext1_wakeup_status()
      : 0ULL;
  const bool userButtonWake = wakeCause == ESP_SLEEP_WAKEUP_EXT1
      && ext1WakeStatusContainsUserButton(ext1WakeStatus, board_.buttons.user);
  if (wakeCause == ESP_SLEEP_WAKEUP_EXT1) {
    // EXT1 leaves an RTC-capable pad under RTC IO control. Restore GPIO4
    // before applying its normal runtime input/pull-up configuration.
    rtc_gpio_deinit(static_cast<gpio_num_t>(board_.buttons.user));
  }
  pinMode(board_.buttons.user, INPUT_PULLUP);
  if (board_.audio.paEnable != kNoPin) {
    pinMode(board_.audio.paEnable, OUTPUT);
    digitalWrite(board_.audio.paEnable, LOW);
  }
  const int audioPins[] = {
    board_.audio.mclk, board_.audio.ws, board_.audio.bclk,
    board_.audio.din, board_.audio.dout,
  };
  for (const int pin : audioPins) {
    if (pin != kNoPin) pinMode(pin, INPUT);
  }
  if (userButtonWake) {
    INK_LOG_INFO("key1_woke", "Wake source confirmed as KEY1 GPIO4");
    wokeFromUserButton_ = true;
    delay(30);
    const uint32_t pressedAt = millis();
    while (digitalRead(board_.buttons.user) == LOW
           && millis() - pressedAt < kUserButtonHoldMeasurementLimitMs) {
      delay(20);
    }
    const uint32_t heldMs = millis() - pressedAt;
    forceNetworkRefresh_ = shouldForceNetworkRefresh(heldMs);
    recoveryServiceRequested_ = shouldRequestRecoveryService(heldMs);
    delay(30);
    if (!forceNetworkRefresh_ && !recoveryServiceRequested_) {
      // The first click woke EXT1. A second debounced click within the same
      // window requests the read-only power page instead of a photo refresh.
      batteryStatusRequested_ = waitForSecondUserButtonClick(board_.buttons.user);
    }
  }

  const bool i2cLinesReady = recoverI2cBusLines(board_.i2c);
  PP_LOG("[I2C] recovery=%d sda=%d scl=%d\n",
         i2cLinesReady ? 1 : 0,
         digitalRead(board_.i2c.sda), digitalRead(board_.i2c.scl));
  if (i2cLinesReady
      && Wire.begin(board_.i2c.sda, board_.i2c.scl, board_.i2c.clockHz)) {
    Wire.setTimeOut(kI2cTimeoutMs);
    const bool pmicReady = impl_->power.begin();
    // Keep ALDO3 / Audio_VCC powered. On Rev2.0 hardware, disabling this rail
    // can leave an unpowered audio device clamping the shared SDA/SCL bus; the
    // next TG28 REG95 read then fails before EPD power can be prepared. The PA
    // remains disabled on GPIO7, so this restores the previously safe rail
    // state without enabling audio output or changing ALDO4.
    const bool audioReady = pmicReady;
    if (audioReady) {
      const auto sensorSleep = impl_->sensor.disableMeasurements();
      if (sensorSleep != photopainter_sensor::SleepResult::CommandAccepted) {
        INK_LOG_WARN("photopainter_sensor_sleep_unconfirmed",
          "Temperature/humidity disabled; SHTC3 sleep command unconfirmed");
      }
      INK_LOG_INFO("photopainter_environment_disabled", "Temperature/humidity sampling disabled");
      rtcReady_ = impl_->rtc.begin();
    } else {
      lastError_ = impl_->power.lastError();
    }
    PP_LOG("[I2C] pmic=%s ready=%d environment=disabled rtc=%d\n",
           pmicTypeName(impl_->power.type()), pmicReady ? 1 : 0, rtcReady_ ? 1 : 0);
  }

  const bool pristineStorage = storagePartitionErased();
  storageReady_ = FFat.begin(
    false,      // A mount error must never erase committed runtime data.
    "/ffat",
    8,
    "fat"
  );
  if (!storageReady_ && pristineStorage) {
    char partitionLabel[] = "fat";
    storageReady_ = FFat.format(false, partitionLabel) && FFat.begin(false, "/ffat", 8, "fat");
  }
  if (!storageReady_) {
    storageCorrupt_ = true;
    lastError_ = "STORAGE_CORRUPT";
  } else {
    const char* directories[] = {
      "/inktime", "/inktime/schedule",
      "/inktime/frames", "/inktime/journal", "/inktime/state",
    };
    for (const char* directory : directories) {
      if (!FFat.exists(directory) && !FFat.mkdir(directory)) {
        storageReady_ = false;
        lastError_ = "STORAGE-DIRECTORY";
        break;
      }
    }
    if (!storageReady_) FFat.end();
  }
  if (storageReady_) {
    impl_->ioBuffer = static_cast<uint8_t*>(
      heap_caps_malloc(kIoChunkSize, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)
    );
    if (impl_->ioBuffer == nullptr) {
      cacheStatus_ = CacheStatus::Disabled;
      lastError_ = "STORAGE-BOUNCE-BUFFER";
    } else {
      cacheStatus_ = CacheStatus::Miss;
      recoverFormalFrameArtifacts();
    }
  }
  PP_LOG("[FFAT] ready=%d cache=%s\n", storageReady_ ? 1 : 0, cacheStatusName(cacheStatus_));
  // Hardware readiness is fatal for framebuffer work and must take priority
  // over optional storage/I2C diagnostics when setup reports its primary error.
  if (!psramReady_) lastError_ = "DEVICE-PSRAM";
  else if (!flashReady_) lastError_ = "DEVICE-FLASH";
  return hardwareReady_;
}

uint8_t* PhotoPainterSupport::allocateWireBuffer(size_t length) const {
  if (!hardwareReady_ || length == 0) return nullptr;
  return static_cast<uint8_t*>(
    heap_caps_malloc(length, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT)
  );
}

bool PhotoPainterSupport::loadFormalFrame(
  const char* sourceSha256,
  DisplayRotation rotation,
  uint8_t** output
) {
  if (output == nullptr) return false;
  *output = nullptr;
  if (!storageReady_ || impl_->ioBuffer == nullptr || !isSha256Hex(sourceSha256)) {
    cacheStatus_ = storageReady_ ? CacheStatus::Miss : CacheStatus::Disabled;
    return false;
  }
  char finalPath[128] = {0};
  char temporaryPath[128] = {0};
  char backupPath[128] = {0};
  if (!makeFormalFramePaths(
        sourceSha256, rotation, finalPath, temporaryPath, backupPath, sizeof(finalPath))) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  bool invalidPrimary = false;
  cacheStatus_ = CacheStatus::Miss;
  for (uint8_t attempt = 0; attempt < 2; ++attempt) {
    const bool primary = attempt == 0;
    const char* path = primary ? finalPath : backupPath;
    if (!FFat.exists(path)) continue;
    File file = FFat.open(path, FILE_READ);
    if (!file) {
      cacheStatus_ = CacheStatus::Error;
      continue;
    }
    if (static_cast<size_t>(file.size()) != sizeof(FormalFrameHeader) + kPhotoPainterFrameBytes) {
      file.close();
      if (primary) invalidPrimary = true;
      cacheStatus_ = CacheStatus::Invalid;
      continue;
    }
    FormalFrameHeader header = {};
    const size_t headerReceived = file.read(reinterpret_cast<uint8_t*>(&header), sizeof(header));
    storageReadBytes_ += static_cast<uint32_t>(headerReceived);
    if (headerReceived != sizeof(header)) {
      file.close();
      cacheStatus_ = CacheStatus::Error;
      continue;
    }
    uint8_t* framebuffer = allocateWireBuffer(kPhotoPainterFrameBytes);
    if (framebuffer == nullptr) {
      file.close();
      cacheStatus_ = CacheStatus::Error;
      lastError_ = "DEVICE-PSRAM-ALLOC";
      return false;
    }
    size_t total = 0;
    while (total < kPhotoPainterFrameBytes) {
      const size_t requested = min(kIoChunkSize, kPhotoPainterFrameBytes - total);
      const size_t received = file.read(impl_->ioBuffer, requested);
      storageReadBytes_ += static_cast<uint32_t>(received);
      if (received != requested) break;
      memcpy(framebuffer + total, impl_->ioBuffer, received);
      total += received;
    }
    file.close();
    if (total != kPhotoPainterFrameBytes) {
      heap_caps_free(framebuffer);
      cacheStatus_ = CacheStatus::Error;
      continue;
    }
    if (validateFormalFrameHeader(header, sourceSha256, rotation, framebuffer, total)
        != CacheValidation::Valid) {
      heap_caps_free(framebuffer);
      if (primary) invalidPrimary = true;
      cacheStatus_ = CacheStatus::Invalid;
      continue;
    }
    if (primary) {
      FFat.remove(backupPath);
    } else {
      // Only a fully verified backup may replace an invalid primary. An open
      // error or short read leaves both copies in place for the next wake.
      if (invalidPrimary) FFat.remove(finalPath);
      if (!FFat.exists(finalPath)) FFat.rename(backupPath, finalPath);
    }
    *output = framebuffer;
    cacheStatus_ = CacheStatus::Hit;
    return true;
  }
  return false;
}

bool PhotoPainterSupport::convertFrame(
  const uint8_t* wire,
  size_t wireLength,
  bool indexed4,
  DisplayRotation rotation,
  uint8_t** output
) {
  if (output == nullptr) return false;
  *output = nullptr;
  uint8_t* framebuffer = allocateWireBuffer(kPhotoPainterFrameBytes);
  if (framebuffer == nullptr) {
    lastError_ = "DEVICE-PSRAM-ALLOC";
    return false;
  }
  bool invalidLogicalPalette = false;
  if (!convertWireFrameToNative(
        wire, wireLength, indexed4, rotation, framebuffer, kPhotoPainterFrameBytes,
        &invalidLogicalPalette)) {
    heap_caps_free(framebuffer);
    lastError_ = invalidLogicalPalette
      ? "FRAME_INVALID_PALETTE_INDEX"
      : "DEVICE-FRAME-CONVERT";
    return false;
  }
  *output = framebuffer;
  return true;
}

// Read back the closed temporary file before touching the last good copy.
static bool stagedBytesMatch(File& file, const uint8_t* expected, size_t length) {
  uint8_t buffer[512];
  while (length > 0) {
    const size_t count = length < sizeof(buffer) ? length : sizeof(buffer);
    if (file.read(buffer, count) != count || memcmp(buffer, expected, count) != 0) return false;
    expected += count;
    length -= count;
  }
  return true;
}

bool PhotoPainterSupport::writeFormalFrame(
  const char* sourceSha256,
  DisplayRotation rotation,
  const uint8_t* framebuffer,
  size_t length
) {
  if (!storageReady_ || impl_->ioBuffer == nullptr || !isSha256Hex(sourceSha256)
      || framebuffer == nullptr || length != kPhotoPainterFrameBytes) {
    cacheStatus_ = storageReady_ ? CacheStatus::Error : CacheStatus::Disabled;
    return false;
  }
  struct FormalFrameInFlightGuard final {
    String& value;
    explicit FormalFrameInFlightGuard(String& target, const char* source)
        : value(target) { value = source; }
    ~FormalFrameInFlightGuard() { value = ""; }
  } inFlight(formalFrameInFlightSha256_, sourceSha256);
  char finalPath[128] = {0};
  char temporaryPath[128] = {0};
  char backupPath[128] = {0};
  if (!makeFormalFramePaths(
        sourceSha256, rotation, finalPath, temporaryPath, backupPath, sizeof(finalPath))) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  if (!restoreStorageBackup(finalPath, backupPath)) {
    lastError_ = "STORAGE-RECOVERY";
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  if (!FFat.exists(finalPath) && countFormalFrameFiles() >= kFormalFrameMaximumFiles) {
    lastError_ = "STORAGE-FRAME-LIMIT";
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  // An interrupted attempt's .tmp is never committed data. Reclaim it before
  // checking space, otherwise retrying that same frame can stay STORAGE-FULL.
  if (FFat.exists(temporaryPath) && !FFat.remove(temporaryPath)) {
    lastError_ = "STORAGE-TEMP-CLEANUP";
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  const uint64_t requiredBytes = sizeof(FormalFrameHeader) + kPhotoPainterFrameBytes;
  if (FFat.freeBytes() < kFormalFrameStorageReserveBytes + requiredBytes) {
    lastError_ = "STORAGE-FULL";
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  File file = FFat.open(temporaryPath, FILE_WRITE);
  if (!file) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  const uint32_t writeStarted = millis();
  const FormalFrameHeader header = makeFormalFrameHeader(
    sourceSha256, rotation, framebuffer, length);
  const size_t headerWritten = file.write(
    reinterpret_cast<const uint8_t*>(&header), sizeof(header));
  storageWriteBytes_ += static_cast<uint32_t>(headerWritten);
  bool writeOk = headerWritten == sizeof(header);
  size_t total = 0;
  while (writeOk && total < length) {
    const size_t requested = min(kIoChunkSize, length - total);
    memcpy(impl_->ioBuffer, framebuffer + total, requested);
    const size_t written = file.write(impl_->ioBuffer, requested);
    storageWriteBytes_ += static_cast<uint32_t>(written);
    writeOk = written == requested;
    total += written;
  }
  file.flush();
  file.close();
  storageWriteDurationMs_ += millis() - writeStarted;
  File verified = FFat.open(temporaryPath, FILE_READ);
  const bool matches = writeOk && total == length && verified && verified.size() == sizeof(header) + length
    && stagedBytesMatch(verified, reinterpret_cast<const uint8_t*>(&header), sizeof(header))
    && stagedBytesMatch(verified, framebuffer, length);
  verified.close();
  if (!matches) {
    FFat.remove(temporaryPath);
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(backupPath);
  const bool movedOld = !FFat.exists(finalPath) || FFat.rename(finalPath, backupPath);
  const bool installed = movedOld && FFat.rename(temporaryPath, finalPath);
  if (!installed) {
    FFat.remove(temporaryPath);
    if (!FFat.exists(finalPath) && FFat.exists(backupPath)) FFat.rename(backupPath, finalPath);
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(backupPath);
  cacheStatus_ = CacheStatus::Written;
  return true;
}

namespace {

class ProtectedFormalFrames final {
 public:
  bool add(const char* sourceSha256) {
    if (!isSha256Hex(sourceSha256)) return true;
    for (size_t index = 0; index < count_; ++index) {
      if (values_[index].equalsIgnoreCase(sourceSha256)) return true;
    }
    if (count_ >= kFormalFrameReferenceLimit) return false;
    values_[count_++] = sourceSha256;
    return true;
  }

  bool contains(const String& sourceSha256) const {
    for (size_t index = 0; index < count_; ++index) {
      if (values_[index].equalsIgnoreCase(sourceSha256)) return true;
    }
    return false;
  }

 private:
  String values_[kFormalFrameReferenceLimit];
  size_t count_ = 0;
};

bool addScheduleFrameReferences(
  const char* scheduleJson,
  ProtectedFormalFrames& protectedFrames
) {
  if (scheduleJson == nullptr || scheduleJson[0] == '\0') return true;
  JsonDocument document;
  if (deserializeJson(document, scheduleJson) || document.overflowed()) return false;
  const JsonVariantConst rawSlots = document["slots"];
  if (!rawSlots.is<JsonArrayConst>()) return false;
  const JsonArrayConst slots = rawSlots.as<JsonArrayConst>();
  if (slots.size() > kFormalFrameReferenceLimit) return false;
  for (size_t index = 0; index < slots.size(); ++index) {
    const JsonVariantConst rawSlot = slots[index];
    if (!rawSlot.is<JsonObjectConst>()) continue;
    const String sourceSha256 = rawSlot["sha256"] | "";
    if (!protectedFrames.add(sourceSha256.c_str())) return false;
  }
  return true;
}

bool scheduleJsonSafeForGc(
  const char* scheduleJson,
  const char* finalPath,
  const char* backupPath
) {
  if (!FFat.exists(finalPath) && !FFat.exists(backupPath)) return true;
  if (scheduleJson == nullptr || scheduleJson[0] == '\0') return false;
  JsonDocument document;
  if (deserializeJson(document, scheduleJson) || document.overflowed()) return false;
  return document["slots"].is<JsonArrayConst>();
}

bool formalFrameShaFromPath(const String& path, String& sourceSha256) {
  const int slash = path.lastIndexOf('/');
  const String filename = slash >= 0 ? path.substring(slash + 1) : path;
  if (filename.length() != 71U && filename.length() != 73U) return false;
  if (!filename.endsWith(".itf")) return false;
  const String suffix = filename.substring(64U);
  if (suffix != "-r0.itf" && suffix != "-r180.itf") return false;
  sourceSha256 = filename.substring(0, 64U);
  return isSha256Hex(sourceSha256.c_str());
}


size_t countFormalFrameFiles() {
  File directory = FFat.open("/inktime/frames");
  if (!directory || !directory.isDirectory()) {
    if (directory) directory.close();
    // A failed inventory must not grant permission to create a new frame.
    return kFormalFrameMaximumFiles;
  }
  size_t count = 0U;
  size_t scanned = 0U;
  File file = directory.openNextFile();
  while (file && count <= kFormalFrameMaximumFiles
      && scanned < kFormalFrameGcMaxScansPerWake) {
    ++scanned;
    String sourceSha256;
    if (!file.isDirectory() && formalFrameShaFromPath(file.name(), sourceSha256)) ++count;
    file.close();
    file = directory.openNextFile();
  }
  const bool incomplete = static_cast<bool>(file);
  if (file) file.close();
  directory.close();
  // Transaction artifacts can consume the scan budget before all .itf files
  // are seen. Fail closed rather than undercounting the hard capacity limit.
  return incomplete ? kFormalFrameMaximumFiles : count;
}

}  // namespace

void PhotoPainterSupport::recoverFormalFrameArtifacts() {
  // Inventory first: mutating an open directory iterator can skip entries.
  String paths[kFormalFrameGcMaxScansPerWake];
  size_t count = 0;
  File directory = FFat.open("/inktime/frames");
  if (!directory || !directory.isDirectory()) return;
  File file = directory.openNextFile();
  while (file && count < kFormalFrameGcMaxScansPerWake) {
    String name = file.name();
    paths[count++] = file.isDirectory() ? String("")
      : (name.startsWith("/") ? name : String("/inktime/frames/") + name);
    file.close();
    file = directory.openNextFile();
  }
  if (file) file.close();
  directory.close();
  for (size_t index = 0; index < count; ++index) {
    const String path = paths[index];
    if (!path.endsWith(".tmp") && !path.endsWith(".bak")) continue;
    const String finalPath = path.substring(0, path.length() - 4) + ".itf";
    String sha;
    if (!formalFrameShaFromPath(finalPath, sha)) continue;
    if (path.endsWith(".tmp")) FFat.remove(path.c_str());
    else if (!FFat.exists(finalPath.c_str())) FFat.rename(path.c_str(), finalPath.c_str());
    else {
      uint8_t* frame = nullptr;
      const DisplayRotation rotation = finalPath.endsWith("-r180.itf")
        ? DisplayRotation::Rotate180 : DisplayRotation::Rotate0;
      // load validates the final, retries its backup, and removes only invalid
      // copies or a backup made redundant by a fully validated final.
      if (loadFormalFrame(sha.c_str(), rotation, &frame)) heap_caps_free(frame);
    }
  }
}

bool PhotoPainterSupport::runFormalFrameGc(
  const char* activeScheduleJson,
  const char* stagedNextScheduleJson,
  const char* currentFrameSha256,
  const char* lastGoodFrameSha256,
  const char* inFlightFrameSha256,
  const char* recoveryFrameSha256,
  const char* incomingScheduleJson,
  DisplayRotation incomingRotation
) {
  if (!storageReady_) return false;
  if (!scheduleJsonSafeForGc(
        activeScheduleJson, "/inktime/schedule/active.json", "/inktime/schedule/active.bak")
      || !scheduleJsonSafeForGc(
        stagedNextScheduleJson,
        "/inktime/schedule/staged_next.json",
        "/inktime/schedule/staged_next.bak")) {
    return false;
  }

  ProtectedFormalFrames protectedFrames;
  if (!addScheduleFrameReferences(activeScheduleJson, protectedFrames)
      || !addScheduleFrameReferences(stagedNextScheduleJson, protectedFrames)) {
    return false;
  }
  if (!protectedFrames.add(currentFrameSha256)
      || !protectedFrames.add(lastGoodFrameSha256)
      || !protectedFrames.add(inFlightFrameSha256)
      || !protectedFrames.add(recoveryFrameSha256)) return false;
  // The internal guard covers a formal write that is in progress even if the
  // caller did not pass the optional in-flight reference explicitly.
  if (!protectedFrames.add(formalFrameInFlightSha256_.c_str())) return false;

  size_t missing = 0;
  if (incomingScheduleJson != nullptr) {
    JsonDocument incoming;
    if (deserializeJson(incoming, incomingScheduleJson) || incoming.overflowed()
        || !incoming["slots"].is<JsonArrayConst>()) return false;
    const JsonArrayConst slots = incoming["slots"].as<JsonArrayConst>();
    if (slots.size() > 16) return false;
    for (size_t index = 0; index < slots.size(); ++index) {
      const JsonVariantConst slot = slots[index];
      const String sha = slot["sha256"] | "";
      if (!isSha256Hex(sha.c_str())) return false;
      bool duplicate = false;
      for (size_t previous = 0; previous < index; ++previous) {
        const String previousSha = slots[previous]["sha256"] | "";
        if (sha.equalsIgnoreCase(previousSha)) duplicate = true;
      }
      if (duplicate) continue;
      if (!protectedFrames.add(sha.c_str())) return false;
      uint8_t* frame = nullptr;
      if (loadFormalFrame(sha.c_str(), incomingRotation, &frame)) heap_caps_free(frame);
      else ++missing;
    }
  }
  const size_t formalFrameFiles = countFormalFrameFiles();
  const uint64_t freeBytes = FFat.freeBytes();
  const uint64_t requiredFree = kFormalFrameFreeSpaceFloorBytes
    + missing * kFormalFrameRecordBytes;
  const bool pressure = freeBytes < requiredFree;
  const bool batch = incomingScheduleJson != nullptr;
  if (!pressure && (batch ? formalFrameFiles + missing <= kFormalFrameMaximumFiles
                          : formalFrameFiles < kFormalFrameMaximumFiles)) return true;

  File directory = FFat.open("/inktime/frames");
  if (!directory || !directory.isDirectory()) {
    if (directory) directory.close();
    return false;
  }
  String paths[kFormalFrameGcMaxScansPerWake];
  uint32_t sizes[kFormalFrameGcMaxScansPerWake] = {};
  size_t scannedThisWake = 0;
  File file = directory.openNextFile();
  while (file && scannedThisWake < kFormalFrameGcMaxScansPerWake) {
    const String entryName = file.name();
    const String path = entryName.startsWith("/")
      ? entryName : String("/inktime/frames/") + entryName;
    String sourceSha256;
    if (!file.isDirectory() && formalFrameShaFromPath(path, sourceSha256)) {
      paths[scannedThisWake] = path;
      sizes[scannedThisWake] = static_cast<uint32_t>(file.size());
    }
    ++scannedThisWake;
    file.close();
    file = directory.openNextFile();
  }
  if (file) file.close();
  directory.close();
  uint8_t deletedThisWake = 0U;
  for (size_t index = 0; index < scannedThisWake
      && deletedThisWake < (batch ? kFormalFrameMaximumFiles : kFormalFrameGcMaxDeletesPerWake);
      ++index) {
    const String path = paths[index];
    String sourceSha256;
    if (!formalFrameShaFromPath(path, sourceSha256)) continue;
    const uint32_t fileBytes = sizes[index];
    if (protectedFrames.contains(sourceSha256)) {
      if (gcSkippedProtected_ < UINT32_MAX) ++gcSkippedProtected_;
    } else if (FFat.remove(path.c_str())) {
      if (gcDeletedFiles_ < UINT32_MAX) ++gcDeletedFiles_;
      if (UINT32_MAX - gcDeletedBytes_ < fileBytes) gcDeletedBytes_ = UINT32_MAX;
      else gcDeletedBytes_ += fileBytes;
      ++deletedThisWake;
      if (batch && formalFrameFiles - deletedThisWake + missing <= kFormalFrameMaximumFiles
          && FFat.freeBytes() >= requiredFree) break;
    }
  }
  return !batch || (countFormalFrameFiles() + missing <= kFormalFrameMaximumFiles
    && FFat.freeBytes() >= requiredFree);
}

bool PhotoPainterSupport::writeActiveSchedule(const char* json, size_t length) {
  static constexpr size_t kMaxScheduleBytes = 32768U;
  if (!storageReady_ || json == nullptr || length == 0 || length > kMaxScheduleBytes) {
    cacheStatus_ = storageReady_ ? CacheStatus::Error : CacheStatus::Disabled;
    return false;
  }
  char finalPath[64] = {0};
  char temporaryPath[64] = {0};
  char backupPath[64] = {0};
  if (!makeActiveSchedulePaths(
        finalPath, temporaryPath, backupPath, sizeof(finalPath))) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  if (!restoreStorageBackup(finalPath, backupPath)) {
    lastError_ = "STORAGE-RECOVERY";
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(temporaryPath);
  File file = FFat.open(temporaryPath, FILE_WRITE);
  if (!file) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  const uint32_t writeStarted = millis();
  const size_t written = file.write(
    reinterpret_cast<const uint8_t*>(json), length);
  storageWriteBytes_ += static_cast<uint32_t>(written);
  file.flush();
  file.close();
  storageWriteDurationMs_ += millis() - writeStarted;
  File verified = FFat.open(temporaryPath, FILE_READ);
  const bool matches = written == length && verified && verified.size() == length
    && stagedBytesMatch(verified, reinterpret_cast<const uint8_t*>(json), length);
  verified.close();
  if (!matches) {
    FFat.remove(temporaryPath);
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(backupPath);
  const bool movedOld = !FFat.exists(finalPath) || FFat.rename(finalPath, backupPath);
  const bool installed = movedOld && FFat.rename(temporaryPath, finalPath);
  if (!installed) {
    FFat.remove(temporaryPath);
    if (!FFat.exists(finalPath) && FFat.exists(backupPath)) FFat.rename(backupPath, finalPath);
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(backupPath);
  cacheStatus_ = CacheStatus::Written;
  return true;
}

bool PhotoPainterSupport::readActiveSchedule(String& json) {
  static constexpr size_t kMaxScheduleBytes = 32768U;
  json = "";
  if (!storageReady_) {
    cacheStatus_ = CacheStatus::Disabled;
    return false;
  }
  char finalPath[64] = {0};
  char temporaryPath[64] = {0};
  char backupPath[64] = {0};
  if (!makeActiveSchedulePaths(
        finalPath, temporaryPath, backupPath, sizeof(finalPath))) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  if (!FFat.exists(finalPath) && FFat.exists(backupPath)) FFat.rename(backupPath, finalPath);
  File file = FFat.open(finalPath, FILE_READ);
  if (!file || file.size() <= 0 || static_cast<size_t>(file.size()) > kMaxScheduleBytes) {
    if (file) file.close();
    cacheStatus_ = CacheStatus::Miss;
    return false;
  }
  const size_t length = static_cast<size_t>(file.size());
  json.reserve(length + 1U);
  for (size_t offset = 0; offset < length; ++offset) {
    const int value = file.read();
    if (value < 0) break;
    ++storageReadBytes_;
    json += static_cast<char>(value);
    if (json.length() != offset + 1U) break;
  }
  file.close();
  if (json.length() != length) {
    json = "";
    cacheStatus_ = CacheStatus::Invalid;
    return false;
  }
  cacheStatus_ = CacheStatus::Hit;
  return true;
}

namespace {

String scheduleIdFromJson(const String& json) {
  if (json.length() == 0U) return "";
  JsonDocument document;
  if (deserializeJson(document, json) || document.overflowed()) return "";
  const JsonVariantConst rawScheduleId = document["schedule_id"];
  if (!rawScheduleId.is<const char*>()) return "";
  const String scheduleId = rawScheduleId.as<const char*>();
  if (scheduleId.length() == 0U || scheduleId.length() > 128U) return "";
  return scheduleId;
}

}  // namespace

String PhotoPainterSupport::activeScheduleId() {
  String json;
  return readActiveSchedule(json) ? scheduleIdFromJson(json) : String("");
}

bool PhotoPainterSupport::writeStagedNextSchedule(const char* json, size_t length) {
  static constexpr size_t kMaxScheduleBytes = 32768U;
  if (!storageReady_ || json == nullptr || length == 0 || length > kMaxScheduleBytes) {
    cacheStatus_ = storageReady_ ? CacheStatus::Error : CacheStatus::Disabled;
    return false;
  }
  char finalPath[64] = {0};
  char temporaryPath[64] = {0};
  char backupPath[64] = {0};
  if (!makeStagedNextSchedulePaths(
        finalPath, temporaryPath, backupPath, sizeof(finalPath))) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  if (!restoreStorageBackup(finalPath, backupPath)) {
    lastError_ = "STORAGE-RECOVERY";
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(temporaryPath);
  File file = FFat.open(temporaryPath, FILE_WRITE);
  if (!file) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  const uint32_t writeStarted = millis();
  const size_t written = file.write(reinterpret_cast<const uint8_t*>(json), length);
  storageWriteBytes_ += static_cast<uint32_t>(written);
  file.flush();
  file.close();
  storageWriteDurationMs_ += millis() - writeStarted;
  File verified = FFat.open(temporaryPath, FILE_READ);
  const bool matches = written == length && verified && verified.size() == length
    && stagedBytesMatch(verified, reinterpret_cast<const uint8_t*>(json), length);
  verified.close();
  if (!matches) {
    FFat.remove(temporaryPath);
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(backupPath);
  const bool movedOld = !FFat.exists(finalPath) || FFat.rename(finalPath, backupPath);
  const bool installed = movedOld && FFat.rename(temporaryPath, finalPath);
  if (!installed) {
    FFat.remove(temporaryPath);
    if (!FFat.exists(finalPath) && FFat.exists(backupPath)) FFat.rename(backupPath, finalPath);
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(backupPath);
  cacheStatus_ = CacheStatus::Written;
  return true;
}

bool PhotoPainterSupport::readStagedNextSchedule(String& json) {
  static constexpr size_t kMaxScheduleBytes = 32768U;
  json = "";
  if (!storageReady_) {
    cacheStatus_ = CacheStatus::Disabled;
    return false;
  }
  char finalPath[64] = {0};
  char temporaryPath[64] = {0};
  char backupPath[64] = {0};
  if (!makeStagedNextSchedulePaths(
        finalPath, temporaryPath, backupPath, sizeof(finalPath))) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  if (!FFat.exists(finalPath) && FFat.exists(backupPath)) FFat.rename(backupPath, finalPath);
  File file = FFat.open(finalPath, FILE_READ);
  if (!file || file.size() <= 0 || static_cast<size_t>(file.size()) > kMaxScheduleBytes) {
    if (file) file.close();
    cacheStatus_ = CacheStatus::Miss;
    return false;
  }
  const size_t length = static_cast<size_t>(file.size());
  json.reserve(length + 1U);
  for (size_t offset = 0; offset < length; ++offset) {
    const int value = file.read();
    if (value < 0) break;
    ++storageReadBytes_;
    json += static_cast<char>(value);
    if (json.length() != offset + 1U) break;
  }
  file.close();
  if (json.length() != length) {
    json = "";
    cacheStatus_ = CacheStatus::Invalid;
    return false;
  }
  cacheStatus_ = CacheStatus::Hit;
  return true;
}

String PhotoPainterSupport::stagedNextScheduleId() {
  String json;
  return readStagedNextSchedule(json) ? scheduleIdFromJson(json) : String("");
}

bool PhotoPainterSupport::clearStagedNextSchedule() {
  if (!storageReady_) {
    cacheStatus_ = CacheStatus::Disabled;
    return false;
  }
  char finalPath[64] = {0};
  char temporaryPath[64] = {0};
  char backupPath[64] = {0};
  if (!makeStagedNextSchedulePaths(
        finalPath, temporaryPath, backupPath, sizeof(finalPath))) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  for (const char* path : {backupPath, temporaryPath, finalPath}) {
    if (FFat.exists(path) && (!FFat.remove(path) || FFat.exists(path))) {
      cacheStatus_ = CacheStatus::Error;
      return false;
    }
  }
  cacheStatus_ = CacheStatus::Written;
  return true;
}

bool PhotoPainterSupport::promoteStagedNextSchedule() {
  if (!storageReady_) {
    cacheStatus_ = CacheStatus::Disabled;
    return false;
  }
  char activeFinal[64] = {0};
  char activeTemporary[64] = {0};
  char activeBackup[64] = {0};
  char stagedFinal[64] = {0};
  char stagedTemporary[64] = {0};
  char stagedBackup[64] = {0};
  if (!makeActiveSchedulePaths(
        activeFinal, activeTemporary, activeBackup, sizeof(activeFinal))
      || !makeStagedNextSchedulePaths(
        stagedFinal, stagedTemporary, stagedBackup, sizeof(stagedFinal))) {
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  if (!FFat.exists(stagedFinal) && FFat.exists(stagedBackup)) FFat.rename(stagedBackup, stagedFinal);
  if (!FFat.exists(stagedFinal)) {
    cacheStatus_ = CacheStatus::Miss;
    return false;
  }
  if (!restoreStorageBackup(activeFinal, activeBackup)) {
    lastError_ = "STORAGE-RECOVERY";
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(activeBackup);
  const bool movedActive = !FFat.exists(activeFinal) || FFat.rename(activeFinal, activeBackup);
  const bool installed = movedActive && FFat.rename(stagedFinal, activeFinal);
  if (!installed) {
    if (!FFat.exists(activeFinal) && FFat.exists(activeBackup)) FFat.rename(activeBackup, activeFinal);
    cacheStatus_ = CacheStatus::Error;
    return false;
  }
  FFat.remove(activeTemporary);
  FFat.remove(activeBackup);
  FFat.remove(stagedTemporary);
  FFat.remove(stagedBackup);
  cacheStatus_ = CacheStatus::Written;
  return true;
}

bool PhotoPainterSupport::displayFrame(const uint8_t* framebuffer, size_t length) {
  if (!hardwareReady_ || impl_ == nullptr || framebuffer == nullptr
      || length != kPhotoPainterFrameBytes) {
    lastError_ = "DEVICE-FRAMEBUFFER";
    return false;
  }
  setBoardIndicator(kPhotoPainterActivityLed, true);
  if (!impl_->power.prepareDisplayPower()) {
    lastError_ = impl_->power.lastError();
    setBoardIndicator(kPhotoPainterActivityLed, false);
    return false;
  }
  const bool initialized = impl_->display.begin();
  if (initialized) {
    // The validated Waveshare factory path leaves the powered controller idle
    // before transferring the first frame.  Keep the same bounded interval on
    // both cold boot and scheduled wake paths.
    delay(kEpdPostInitSettleMs);
  }
  const bool displayed = initialized
      && impl_->display.displayFrame(framebuffer, length);
  const char* displayError = impl_->display.lastError();
  impl_->display.safeShutdown();
  setBoardIndicator(kPhotoPainterActivityLed, false);
  if (!displayed) {
    lastError_ = displayError;
    return false;
  }
  lastRefreshDurationMs_ = impl_->display.lastRefreshDurationMs();
  return true;
}

bool PhotoPainterSupport::displayPairingScreen(
    const char* ssid,
    const char* password,
    const char* setup_url,
    const char* pairing_code,
    const char* footer
) {
  if (!hardwareReady_ || impl_ == nullptr) {
    lastError_ = "DEVICE-PAIRING-DISPLAY";
    return false;
  }
  uint8_t* frame = allocateWireBuffer(kPhotoPainterFrameBytes);
  if (frame == nullptr) {
    lastError_ = "DEVICE-PAIRING-MEMORY";
    return false;
  }
  memset(frame, 0x11, kPhotoPainterFrameBytes);
  const uint8_t scale = 3;
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 42, "INKTIME PAIRING", scale);
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 112, String("WIFI SSID: ") + String(ssid == nullptr ? "" : ssid), scale);
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 182, String("AP PASSWORD: ") + String(password == nullptr ? "" : password), scale);
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 252, String("SETUP: ") + String(setup_url == nullptr ? "" : setup_url), scale);
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 322, String("CODE: ") + String(pairing_code == nullptr ? "" : pairing_code), scale);
  drawPairingText(
    frame,
    kPhotoPainterFrameBytes,
    30,
    392,
    String(footer == nullptr ? "" : footer),
    scale
  );
  const bool displayed = displayFrame(frame, kPhotoPainterFrameBytes);
  heap_caps_free(frame);
  return displayed;
}

bool PhotoPainterSupport::displayPowerStatusScreen() {
  if (!hardwareReady_ || impl_ == nullptr) {
    lastError_ = "DEVICE-POWER-DISPLAY";
    return false;
  }
  impl_->power.refreshMeasurements();
  uint8_t* frame = allocateWireBuffer(kPhotoPainterFrameBytes);
  if (frame == nullptr) {
    lastError_ = "DEVICE-POWER-MEMORY";
    return false;
  }
  memset(frame, 0x11, kPhotoPainterFrameBytes);
  const uint8_t scale = 3;
  const bool batteryPresent = impl_->power.batteryPresent();
  const int percent = impl_->power.batteryPercent();
  const float voltage = impl_->power.batteryVoltage();
  const PowerSourceState source = impl_->power.powerSourceState();
  const ChargeState charge = impl_->power.chargeState();
  const String batteryText = batteryPresent && percent >= 0
      ? String("BATTERY: ") + String(percent) + String(" PERCENT")
      : String("BATTERY: UNKNOWN");
  const String voltageText = batteryPresent && voltage > 0.0f
      ? String("VOLTAGE: ") + String(voltage, 3) + String(" V")
      : String("VOLTAGE: UNKNOWN");
  const char* sourceName = source == PowerSourceState::Usb
      ? "USB"
      : (source == PowerSourceState::Battery ? "BATTERY" : "UNKNOWN");
  const char* chargingName = charge == ChargeState::Unknown
      ? "UNKNOWN"
      : (impl_->power.isCharging() ? "YES" : "NO");
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 42, "INKTIME POWER", scale);
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 112, batteryText, scale);
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 182, voltageText, scale);
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 252,
                  String("POWER: ") + String(sourceName), scale);
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 322,
                  String("CHARGING: ") + String(chargingName), scale);
  drawPairingText(frame, kPhotoPainterFrameBytes, 30, 392,
                  String("STATE: ") + String(chargeStateName(charge)), scale);
  const bool displayed = displayFrame(frame, kPhotoPainterFrameBytes);
  heap_caps_free(frame);
  return displayed;
}

bool PhotoPainterSupport::writeRtc(time_t epoch) {
  return impl_ != nullptr && rtcReady_ && impl_->rtc.writeEpoch(epoch);
}

bool PhotoPainterSupport::readRtc(time_t& epoch) {
  return impl_ != nullptr && rtcReady_ && impl_->rtc.readEpoch(epoch);
}

uint32_t PhotoPainterSupport::i2cRetryCount() const {
  return impl_ == nullptr ? 0U : impl_->i2cTelemetry.retry_count;
}

uint32_t PhotoPainterSupport::i2cBusResetCount() const {
  return impl_ == nullptr ? 0U : impl_->i2cTelemetry.bus_reset_count;
}

uint32_t PhotoPainterSupport::i2cFailClosedCount() const {
  return impl_ == nullptr ? 0U : impl_->i2cTelemetry.fail_closed_count;
}

void PhotoPainterSupport::refreshPowerState() {
  if (impl_ != nullptr) impl_->power.refreshMeasurements();
}

bool PhotoPainterSupport::usbConnected() const {
  return impl_ != nullptr && impl_->power.isUsbConnected();
}

PowerSourceState PhotoPainterSupport::powerSourceState() const {
  return impl_ == nullptr
      ? PowerSourceState::Unknown
      : impl_->power.powerSourceState();
}

PmicType PhotoPainterSupport::pmicType() const {
  return impl_ == nullptr ? PmicType::None : impl_->power.type();
}

float PhotoPainterSupport::batteryVoltage() const {
  return impl_ == nullptr ? 0.0f : impl_->power.batteryVoltage();
}

int PhotoPainterSupport::batteryPercent() const {
  return impl_ == nullptr ? -1 : impl_->power.batteryPercent();
}

void PhotoPainterSupport::prepareForDeepSleep() {
  if (impl_ != nullptr) {
    impl_->display.safeShutdown();
    if (storageReady_) {
      FFat.end();
    }
    if (board_.audio.paEnable != kNoPin) {
      pinMode(board_.audio.paEnable, OUTPUT);
      digitalWrite(board_.audio.paEnable, LOW);
    }
    impl_->power.prepareForDeepSleep();
    Wire.end();
  }
  setBoardIndicator(kPhotoPainterActivityLed, false);
  setBoardIndicator(kPhotoPainterPowerLed, false);
}

void PhotoPainterSupport::enableWakeSources() {
  if (board_.buttons.user == kNoPin || !board_.buttons.userActiveLow) return;
  const uint32_t releaseStarted = millis();
  while (digitalRead(board_.buttons.user) == LOW && millis() - releaseStarted < 2000) delay(20);
  if (digitalRead(board_.buttons.user) == LOW) {
    INK_LOG_WARN("key1_wake_disabled", "KEY1 remained pressed; timer recovery stays enabled");
    return;
  }
  pinMode(board_.buttons.user, INPUT_PULLUP);
  const esp_err_t wakeResult = esp_sleep_enable_ext1_wakeup_io(
    gpioWakeMask(board_.buttons.user),
    ESP_EXT1_WAKEUP_ANY_LOW
  );
  if (wakeResult == ESP_OK) {
    INK_LOG_INFO("key1_wake_ready", "KEY1 EXT1 wake armed");
  } else {
    INK_LOG_WARN("key1_wake_failed", "KEY1 EXT1 setup failed; timer recovery stays enabled");
  }
}

}  // namespace inktime

#endif
