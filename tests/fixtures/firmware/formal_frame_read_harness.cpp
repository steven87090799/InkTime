#include <algorithm>
#include <cassert>
#include <cstdlib>
#include <cstring>
#include <map>
#include <string>
#include <vector>
#include "photopainter_core.h"

using namespace inktime;
using std::min;
using Bytes = std::vector<uint8_t>;
constexpr size_t kIoChunkSize = 4096;
constexpr int FILE_READ = 0;
enum class CacheStatus { Disabled, Miss, Hit, Error, Invalid };
enum class Fault { None, Open, Header, Body };
struct File {
  Bytes* bytes;
  Fault fault;
  size_t offset = 0;
  explicit operator bool() const { return bytes != nullptr; }
  size_t size() const { return bytes->size(); }
  size_t read(uint8_t* dest, size_t n) {
    if ((!offset && fault == Fault::Header) || (offset && fault == Fault::Body)) return 0;
    n = min(n, size() - offset);
    memcpy(dest, bytes->data() + offset, n); offset += n;
    return n;
  }
  void close() {}
};
struct {
  std::map<std::string, Bytes> files;
  Fault fault = Fault::None;
  bool exists(const char* key) { return files.count(key) != 0; }
  File open(const char* key, int) {
    const auto injected = std::string(key) == "final" ? fault : Fault::None;
    return {exists(key) && injected != Fault::Open ? &files.at(key) : nullptr, injected};
  }
  void remove(const char* key) { files.erase(key); }
  bool rename(const char* old, const char* to) {
    if (!exists(old) || exists(to)) return false;
    files[to] = files.at(old); files.erase(old); return true;
  }
} FFat;
bool makeFormalFramePaths(const char*, DisplayRotation, char* f, char* t, char* b, size_t) {
  strcpy(f, "final"); strcpy(t, "temporary"); strcpy(b, "backup"); return true;
}
void heap_caps_free(void* data) { free(data); }
struct PhotoPainterSupport {
  bool storageReady_ = true;
  struct Buffers { uint8_t ioBuffer[kIoChunkSize]; } buffers;
  Buffers* impl_ = &buffers;
  CacheStatus cacheStatus_ = CacheStatus::Miss;
  uint32_t storageReadBytes_ = 0;
  std::string lastError_;
  uint8_t* allocateWireBuffer(size_t n) { return static_cast<uint8_t*>(malloc(n)); }
  bool loadFormalFrame(const char*, DisplayRotation, uint8_t**);
};

/* PRODUCTION */

int main() {
  const auto rotation = DisplayRotation::Rotate0;
  const std::string sha(64, 'a');
  Bytes pixels(kPhotoPainterFrameBytes, 0x11);
  const auto header = makeFormalFrameHeader(sha.c_str(), rotation, pixels.data(), pixels.size());
  Bytes good(sizeof(header));
  memcpy(good.data(), &header, sizeof(header));
  good.insert(good.end(), pixels.begin(), pixels.end());
  PhotoPainterSupport board;
  uint8_t* output = nullptr;
  for (const auto fault : {Fault::Open, Fault::Header, Fault::Body}) {
    FFat.files = {{"final", good}};
    FFat.fault = fault;
    assert(!board.loadFormalFrame(sha.c_str(), rotation, &output));
    assert(output == nullptr && FFat.files.at("final") == good);
    FFat.fault = Fault::None;
    assert(board.loadFormalFrame(sha.c_str(), rotation, &output));
    assert(memcmp(output, pixels.data(), pixels.size()) == 0);
    free(output);
    FFat.files["backup"] = good; FFat.fault = fault;
    assert(board.loadFormalFrame(sha.c_str(), rotation, &output));
    free(output);
    assert(FFat.files.at("final") == good && FFat.files.at("backup") == good);
  }
  FFat.fault = Fault::None;
  FFat.files["final"].back() ^= 1;
  assert(board.loadFormalFrame(sha.c_str(), rotation, &output));
  free(output);
  assert(FFat.files.at("final") == good && !FFat.exists("backup"));
}
