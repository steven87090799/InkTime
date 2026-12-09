#pragma once

#include "photopainter_core.h"
#include "content_notice_bitmaps.h"

namespace inktime {

enum class ContentNotice : uint8_t {
  None = 0,
  EmptyLibrary = 1,
  AnalysisRequired = 2,
  NoEligiblePhotos = 3,
};

inline ContentNotice parseContentNotice(const char* kind) {
  if (kind == nullptr) return ContentNotice::None;
  if (strcmp(kind, "empty_library") == 0) return ContentNotice::EmptyLibrary;
  if (strcmp(kind, "analysis_required") == 0) return ContentNotice::AnalysisRequired;
  if (strcmp(kind, "no_eligible_photos") == 0) return ContentNotice::NoEligiblePhotos;
  return ContentNotice::None;
}

// Legacy firmware stored only the kind. The layout bit forces one redraw after
// upgrading and the rotation bit distinguishes blank-screen notice directions.
constexpr uint8_t kContentNoticeLayoutV2 = 0x10U;
constexpr uint8_t kContentNoticeRotation180 = 0x20U;

inline uint8_t encodeContentNoticeMarker(ContentNotice kind, DisplayRotation rotation) {
  if (kind == ContentNotice::None) return 0U;
  const uint8_t rotationFlag = rotation == DisplayRotation::Rotate180
    ? kContentNoticeRotation180 : 0U;
  return static_cast<uint8_t>(kind) | kContentNoticeLayoutV2 | rotationFlag;
}

inline ContentNotice decodeContentNoticeMarker(uint8_t marker) {
  if ((marker & kContentNoticeLayoutV2) != 0U) {
    marker &= static_cast<uint8_t>(~(kContentNoticeLayoutV2 | kContentNoticeRotation180));
  }
  return marker <= static_cast<uint8_t>(ContentNotice::NoEligiblePhotos)
    ? static_cast<ContentNotice>(marker) : ContentNotice::None;
}

// Draw into a RAM copy of a cached frame or a blank frame. Never overwrite stored
// bytes/hash or turn a diagnostic overlay into a photo-display acknowledgement.
inline bool overlayContentNotice(
    uint8_t* frame, size_t length, ContentNotice kind, DisplayRotation rotation) {
  const uint8_t* bitmap = nullptr;
  switch (kind) {
    case ContentNotice::EmptyLibrary: bitmap = kContentNoticeEmptyLibrary; break;
    case ContentNotice::AnalysisRequired: bitmap = kContentNoticeAnalysisRequired; break;
    case ContentNotice::NoEligiblePhotos: bitmap = kContentNoticeNoEligiblePhotos; break;
    default: return false;
  }
  constexpr uint16_t height = 44;
  if (frame == nullptr || length != kPhotoPainterFrameBytes
      || kPhotoPainterWidth < kContentNoticeTextWidth || kPhotoPainterHeight < height
      || (rotation != DisplayRotation::Rotate0 && rotation != DisplayRotation::Rotate180)) return false;
  const uint16_t left = (kPhotoPainterWidth - kContentNoticeTextWidth) / 2U;
  const uint16_t top = (height - kContentNoticeTextHeight) / 2U;
  for (uint16_t row = 0; row < height; ++row) {
    // Landscape photos are rotated clockwise into the portrait wire layout by
    // the server. Put the footer pixels through the same coordinate mapping.
    const uint16_t wireX = height - 1U - row;
    for (uint16_t x = 0; x < kPhotoPainterWidth; ++x) {
      uint8_t color = row < 2U ? 0U : 1U;  // black separator, white background
      if (row >= top && row < top + kContentNoticeTextHeight
          && x >= left && x < left + kContentNoticeTextWidth) {
        const size_t bit = (row - top) * kContentNoticeTextWidth + x - left;
        if (bitmap[bit / 8U] & (0x80U >> (bit % 8U))) color = 0U;
      }
      PhysicalCoordinate pixel{};
      if (!portraitToPhysical(wireX, x, rotation, pixel)
          || !writePacked4(frame, length, kPhotoPainterWidth, pixel.x, pixel.y, color)) return false;
    }
  }
  return true;
}

}  // namespace inktime
