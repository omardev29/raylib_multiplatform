// tests/race_canary.cpp -- two threads adding to one int with nothing between
// them, so that tests/sanitize_test.cpp can see ThreadSanitizer report it
// under [dev] sanitize = ["thread"] (Omar, 2026-12-12).
//
//     race_canary   a data race in race_on_purpose(), and exit 0 without TSan
//
// A program of its own, not a mode of sanitizer_canary: with a thread in it,
// that one's LeakSanitizer probe missed its leak at half the sizes of the
// environment (a copy of the pointer read as live), and that probe is the one
// that proves LeakSanitizer runs at all. The race is in a function of OURS, by
// name, so a suppression broad enough to swallow our own code would turn it
// silent, and the test red.

#include <cstdio>
#include <string_view>
#include <thread>

namespace {

[[gnu::noinline]] int race_on_purpose(int times) {
    int shared = 0;
    std::thread other([&shared, times] {
        for (int i = 0; i < times; ++i) ++shared;
    });
    for (int i = 0; i < times; ++i) ++shared;
    other.join();
    return shared;
}

} // namespace

int main(int argc, char **argv) {
    // From the command line, so that the compiler cannot see the count coming.
    const std::string_view times = argc > 1 ? argv[1] : "1000";
    std::printf("raced to %d\n", race_on_purpose(static_cast<int>(times.size()) * 1000));
    return 0;
}
