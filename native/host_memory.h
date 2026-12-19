// DeviceParams used to claim 8192 MiB on every host, while the User-Agent
// separately read the real total. Keep the conversion shared and reject a
// missing or overflowing reading rather than wrapping it into a plausible size.
#pragma once

#include <charconv>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <optional>
#include <string_view>

namespace cordial::host_memory {

inline std::optional<int32_t> checked_mib(uint64_t mib) {
    if (mib == 0 || mib > static_cast<uint64_t>(std::numeric_limits<int32_t>::max()))
        return std::nullopt;
    return static_cast<int32_t>(mib);
}

inline bool whitespace(char c) {
    return c == ' ' || c == '\t' || c == '\r' || c == '\n' || c == '\v' || c == '\f';
}

inline std::string_view trim(std::string_view text) {
    while (!text.empty() && whitespace(text.front())) text.remove_prefix(1);
    while (!text.empty() && whitespace(text.back())) text.remove_suffix(1);
    return text;
}

inline std::optional<int32_t> from_meminfo_line(std::string_view line) {
    constexpr std::string_view key = "MemTotal:";
    if (line.substr(0, key.size()) != key) return std::nullopt;
    line = trim(line.substr(key.size()));
    if (line.empty()) return std::nullopt;
    uint64_t kib = 0;
    const auto parsed = std::from_chars(line.data(), line.data() + line.size(), kib);
    if (parsed.ec != std::errc{} || parsed.ptr == line.data() + line.size()
        || !whitespace(*parsed.ptr)) return std::nullopt;
    if (trim(line.substr(static_cast<std::size_t>(parsed.ptr - line.data()))) != "kB")
        return std::nullopt;
    // Linux's meminfo spells kibibytes "kB". The Java field is whole MiB,
    // rounded down, as the User-Agent's original reader already reported it.
    return checked_mib(kib / 1024);
}

inline std::optional<int32_t> from_pages(long pages, long page_size) {
    if (pages <= 0 || page_size <= 0) return std::nullopt;
    const auto count = static_cast<uint64_t>(pages);
    const auto size = static_cast<uint64_t>(page_size);
    if (count > std::numeric_limits<uint64_t>::max() / size) return std::nullopt;
    return checked_mib(count * size / (1024 * 1024));
}

} // namespace cordial::host_memory
