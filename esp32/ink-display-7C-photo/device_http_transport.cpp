#include "device_http_transport.h"

#include <mbedtls/x509_crt.h>
#include <ctype.h>
#include <time.h>

#include <lwip/inet.h>
#include <lwip/ip4_addr.h>

#ifndef INKTIME_DEVICE_ROOT_CA
#define INKTIME_DEVICE_ROOT_CA ""
#endif

namespace {

String authorityFromUrl(const String &url) {
  const int scheme = url.indexOf("://");
  if (scheme < 0) return String("");
  const int start = scheme + 3;
  const String remainder = url.substring(start);
  int end = remainder.length();
  const char separators[] = {'/', '?', '#'};
  for (size_t index = 0U; index < sizeof(separators); ++index) {
    const int found = remainder.indexOf(separators[index]);
    if (found >= 0 && found < end) end = found;
  }
  return remainder.substring(0, end);
}

String hostFromUrl(const String &url) {
  const int scheme = url.indexOf("://");
  if (scheme < 0) return String("");
  String authority = authorityFromUrl(url);
  const int at = authority.indexOf('@');
  if (at >= 0) return String("");
  if (authority.startsWith("[")) {
    const int close = authority.indexOf(']');
    if (close <= 1) return String("");
    if (close + 1 < authority.length() && authority[close + 1] != ':') return String("");
    authority = authority.substring(1, close);
  } else {
    const int colon = authority.lastIndexOf(':');
    if (colon >= 0) {
      if (colon == 0 || authority.indexOf(':') != colon) return String("");
      authority = authority.substring(0, colon);
    }
  }
  authority.toLowerCase();
  return authority;
}

bool validAuthorityPort(const String &authority) {
  String port;
  if (authority.startsWith("[")) {
    const int close = authority.indexOf(']');
    if (close <= 1) return false;
    if (close + 1 == authority.length()) return true;
    if (authority[close + 1] != ':') return false;
    port = authority.substring(close + 2);
  } else {
    const int colon = authority.lastIndexOf(':');
    if (colon < 0) return authority.length() > 0U;
    if (colon == 0 || authority.indexOf(':') != colon) return false;
    port = authority.substring(colon + 1);
  }
  if (port.length() == 0U || port.length() > 5U) return false;
  for (size_t index = 0U; index < port.length(); ++index) {
    if (port[index] < '0' || port[index] > '9') return false;
  }
  const long number = port.toInt();
  return number >= 1L && number <= 65535L;
}

bool isRfc1918LiteralHost(const String &host) {
  ip4_addr_t ipv4;
  if (ip4addr_aton(host.c_str(), &ipv4)) {
    const uint32_t value = lwip_ntohl(ip4_addr_get_u32(&ipv4));
    const uint8_t first = static_cast<uint8_t>(value >> 24U);
    const uint8_t second = static_cast<uint8_t>((value >> 16U) & 0xffU);
    return first == 10U || (first == 172U && second >= 16U && second <= 31U)
      || (first == 192U && second == 168U);
  }
  return false;
}

bool validCa(const String &ca) {
  if (ca.length() < 64U || ca.length() > inktime::kMaxDeviceCaPemBytes
      || ca.indexOf("-----BEGIN CERTIFICATE-----") < 0
      || ca.indexOf("-----END CERTIFICATE-----") < 0
      || ca.indexOf("-----BEGIN PRIVATE KEY-----") >= 0
      || ca.indexOf("-----BEGIN RSA PRIVATE KEY-----") >= 0) {
    return false;
  }
  mbedtls_x509_crt certificate;
  mbedtls_x509_crt_init(&certificate);
  const int result = mbedtls_x509_crt_parse(
      &certificate,
      reinterpret_cast<const unsigned char*>(ca.c_str()),
      ca.length() + 1U);
  bool valid = result == 0 && certificate.raw.p != nullptr && certificate.raw.len > 0U;
  // The portal can accept a trust anchor before first clock sync. Recheck
  // every anchor on every HTTPS use without disabling TLS peer verification.
  const bool clockSet = time(nullptr) >= static_cast<time_t>(1700000000);
  for (const mbedtls_x509_crt* crt = &certificate; valid && crt != nullptr; crt = crt->next) {
#if defined(MBEDTLS_PRIVATE)
    valid = crt->MBEDTLS_PRIVATE(ca_istrue) != 0;
#else
    valid = crt->ca_istrue != 0;
#endif
    valid = valid && mbedtls_x509_crt_check_key_usage(crt, MBEDTLS_X509_KU_KEY_CERT_SIGN) == 0;
    if (clockSet && (mbedtls_x509_time_is_future(&crt->valid_from)
                     || mbedtls_x509_time_is_past(&crt->valid_to))) valid = false;
  }
  mbedtls_x509_crt_free(&certificate);
  return valid;
}

String effectiveCa(const String &configured) {
  return configured.length() > 0 ? configured : String(INKTIME_DEVICE_ROOT_CA);
}

}  // namespace

namespace inktime {

void DeviceHttpTransport::configure(const String &ca_pem) {
  if (ca_pem_ == ca_pem) return;
  closeSession();
  ca_pem_ = ca_pem;
}

bool DeviceHttpTransport::beginSession(
    const String &origin,
    String &error_code,
    String &error_message
) {
  if (session_active_ && session_origin_ == origin) return true;
  closeSession();
  if (!backendUrlAllowed(origin, ca_pem_, error_code)) {
    error_message = "Backend Origin 或 TLS trust anchor 不符合裝置安全政策";
    return false;
  }
  session_origin_ = origin;
  session_active_ = true;
  if (origin.startsWith("https://")) {
    if (effective_ca_pem_.isEmpty()) effective_ca_pem_ = effectiveCa(ca_pem_);
    secure_client_.setCACert(effective_ca_pem_.c_str());
    // Arduino's TLS handshake has its own timeout (seconds), independent of
    // HTTPClient connect/read limits; its default is 120 seconds.
    secure_client_.setHandshakeTimeout(10);
  }
  return true;
}

void DeviceHttpTransport::closeSession() {
  secure_client_.stop();
  secure_client_.setCACert(nullptr);
  effective_ca_pem_ = "";
  plain_client_.stop();
  session_origin_ = "";
  session_active_ = false;
}

bool DeviceHttpTransport::backendUrlAllowed(const String &url, const String &ca_pem, String &error_code) {
  error_code = "";
  const bool https = url.startsWith("https://");
  const bool http = url.startsWith("http://");
  const String host = hostFromUrl(url);
  const String authority = authorityFromUrl(url);
  if ((!https && !http) || host.length() == 0 || authority.indexOf('/') >= 0
      || authority.indexOf('?') >= 0 || authority.indexOf('#') >= 0
      || authority.indexOf('\\') >= 0 || authority.indexOf('@') >= 0
      || url.indexOf('\\') >= 0 || url.indexOf('#') >= 0
      || !validAuthorityPort(authority)) {
    error_code = "DEVICE-URL-INVALID";
    return false;
  }
  for (size_t index = 0U; index < url.length(); ++index) {
    if (url[index] < 0x20 || url[index] == 0x7f) {
      error_code = "DEVICE-URL-INVALID";
      return false;
    }
  }
  if (https && !validCa(effectiveCa(ca_pem))) {
    error_code = "DEVICE-TLS-CA-INVALID";
    return false;
  }
#if INKTIME_ALLOW_INSECURE_DEVICE_HTTP
  if (http && !isRfc1918LiteralHost(host)) {
    error_code = "DEVICE-HTTP-PUBLIC-DISALLOWED";
    return false;
  }
  return true;
#else
  if (http) {
    error_code = "DEVICE-HTTP-DISALLOWED";
    return false;
  }
  return true;
#endif
}

bool DeviceHttpTransport::trustAnchorValid(const String &ca_pem) {
  return validCa(ca_pem);
}

bool DeviceHttpTransport::begin(
    HTTPClient &http,
    const String &url,
    uint32_t timeout_ms,
    String &error_code,
    String &error_message
) {
  if (!backendUrlAllowed(url, ca_pem_, error_code)) {
    error_message = "Backend URL 或 TLS trust anchor 不符合裝置安全政策";
    return false;
  }
  if (session_active_) {
    const int scheme_end = url.indexOf("://");
    int origin_end = url.length();
    const char separators[] = {'/', '?', '#'};
    for (size_t index = 0U; index < sizeof(separators); ++index) {
      const int found = scheme_end >= 0 ? url.indexOf(separators[index], scheme_end + 3) : -1;
      if (found >= 0 && found < origin_end) origin_end = found;
    }
    const String request_origin = url.substring(0, origin_end);
    if (request_origin != session_origin_) {
      error_code = "DEVICE-SESSION-ORIGIN";
      error_message = "Wake HTTP session 不得跨越 Backend Origin";
      return false;
    }
  }
  http.setConnectTimeout(10000);
  http.setTimeout(timeout_ms);
  http.setFollowRedirects(HTTPC_DISABLE_FOLLOW_REDIRECTS);
  if (url.startsWith("https://")) {
    if (effective_ca_pem_.isEmpty()) effective_ca_pem_ = effectiveCa(ca_pem_);
    secure_client_.setCACert(effective_ca_pem_.c_str());
    // Arduino's TLS handshake has its own timeout (seconds), independent of
    // HTTPClient connect/read limits; its default is 120 seconds.
    secure_client_.setHandshakeTimeout(10);
    if (!http.begin(secure_client_, url)) {
      error_code = "DEVICE-TLS-BEGIN";
      error_message = "HTTPS client 初始化失敗";
      return false;
    }
    return true;
  }
#if INKTIME_ALLOW_INSECURE_DEVICE_HTTP
  if (!http.begin(plain_client_, url)) {
    error_code = "DEVICE-HTTP-BEGIN";
    error_message = "HTTP client 初始化失敗";
    return false;
  }
  return true;
#else
  error_code = "DEVICE-HTTP-DISALLOWED";
  error_message = "正式韌體禁止 HTTP";
  return false;
#endif
}

}  // namespace inktime
