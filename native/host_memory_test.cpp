// Memory descriptions must not depend on how busy the machine happens to be,
// or turn an invalid reading into a positive Java int by truncation or overflow.
#include "host_memory.h"

#include <cassert>
#include <cstdio>
#include <initializer_list>
#include <limits>

namespace memory = cordial::host_memory;

int main() {
    assert(memory::from_meminfo_line("MemTotal:        8388608 kB\n") == 8192);
    assert(memory::from_meminfo_line("MemTotal:\t8389631\tkB\r\n") == 8192);
    assert(memory::from_meminfo_line("MemTotal: 1024 kB") == 1);
    assert(!memory::from_meminfo_line("MemAvailable: 8388608 kB\n"));
    assert(!memory::from_meminfo_line("SwapTotal: 8388608 kB\n"));
    std::puts("ok: total memory uses MemTotal in whole MiB");

    for (const auto* line : {
             "", "MemTotal:", "MemTotal: 0 kB", "MemTotal: 1023 kB",
             "MemTotal: -8388608 kB", "MemTotal: +8388608 kB",
             "MemTotal: 8388608", "MemTotal: 8388608 MB", "MemTotal: 8388608kB",
             "MemTotal: 8388608 kB trailing", "MemTotal: 8388608.5 kB",
             "MemTotal: 18446744073709551616 kB", "MemTotal: 2199023255552 kB",
         }) {
        assert(!memory::from_meminfo_line(line));
    }
    assert(memory::from_meminfo_line("MemTotal: 2199023255551 kB")
           == std::numeric_limits<int32_t>::max());
    std::puts("ok: invalid and overflowing meminfo values are unknown");

    assert(memory::from_pages(2097152, 4096) == 8192);
    assert(memory::from_pages(524288, 16384) == 8192);
    assert(memory::from_pages(257, 4096) == 1);
    assert(!memory::from_pages(-1, 4096));
    assert(!memory::from_pages(1, -1));
    assert(!memory::from_pages(0, 4096));
    assert(!memory::from_pages(1, 0));
    assert(!memory::from_pages(1, 4096));
    assert(!memory::from_pages(std::numeric_limits<long>::max(),
                               std::numeric_limits<long>::max()));
    std::puts("ok: physical-page fallback checks units, failure and overflow");
}
