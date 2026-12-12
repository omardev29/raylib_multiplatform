// ---------------------------------------------------------------------------
// The clock seam (src/rmp/app/clock.cpp): one clock for the game and its menus,
// and a test's way to fix it.
//
// The UI read GetFrameTime() itself, so under a fixed step the game advanced
// by the script while the menus faded and repeat-scrolled by wall time, and no
// e2e run could draw the same frame twice. These say the fixed step reaches
// what the game is handed, what frame_delta() reports, and what the UI
// animates by -- and that nothing changes for a run that fixes nothing.
// ---------------------------------------------------------------------------

#include "doctest.h"

#include "../src/rmp/audio/audio_internal.h"
#include "../src/rmp/internal.h"
#include "../src/rmp/scene/scene_internal.h"
#include "../src/rmp/ui/internal.h"

#include <rmp/app.h>
#include <rmp/config.h>
#include <rmp/object.h> // rmp::Callback
#include <rmp/scene.h>

#include <cmath>
#include <cstdint>
#include <memory>
#include <vector>
#include <string>
#include <limits>
#include <optional>

namespace {

// Back to the real clock, no seed, no observer, whatever a case did.
struct Fixture {
    Fixture() { reset(); }
    ~Fixture() { reset(); }
    Fixture(const Fixture &) = delete;
    Fixture &operator=(const Fixture &) = delete;

    static void reset() {
        rmp::app::detail::set_fixed_delta(0);
        rmp::app::detail::set_test_seed(std::nullopt);
        rmp::app::detail::set_frame_observer({});
        rmp::ui::detail::set_test_viewport(0, 0);
        rmp::ui::detail::set_test_frame_time(0);
        (void)rmp::app::detail::step_delta();
    }
};

constexpr float STEP = 1.0f / 60;

} // namespace

TEST_SUITE("app: the clock") {
    TEST_CASE_FIXTURE(
        Fixture, "a fixed step is what the game is handed and what frame_delta says") {
        rmp::app::detail::set_fixed_delta(STEP);
        CHECK(rmp::app::detail::step_delta() == STEP);
        CHECK(rmp::app::detail::frame_delta() == STEP);
        // Every frame, not the first one only.
        CHECK(rmp::app::detail::step_delta() == STEP);
        CHECK(rmp::app::detail::frame_delta() == STEP);
    }

    TEST_CASE_FIXTURE(Fixture, "the UI animates by the same number") {
        rmp::app::detail::set_fixed_delta(STEP);
        (void)rmp::app::detail::step_delta();
        CHECK(rmp::ui::detail::frame_time() == STEP);
        rmp::app::detail::set_fixed_delta(1.0f / 240);
        (void)rmp::app::detail::step_delta();
        CHECK(rmp::ui::detail::frame_time() == 1.0f / 240);
    }

    TEST_CASE_FIXTURE(Fixture, "a headless layout test still sees no time at all") {
        rmp::app::detail::set_fixed_delta(STEP);
        (void)rmp::app::detail::step_delta();
        rmp::ui::detail::set_test_viewport(800, 450);
        CHECK(rmp::ui::detail::frame_time() == 0.0f);
    }

    TEST_CASE_FIXTURE(Fixture,
                      "a headless test can let time go by, and only a headless one") {
        rmp::ui::detail::set_test_viewport(800, 450);
        rmp::ui::detail::set_test_frame_time(0.25f);
        CHECK(rmp::ui::detail::frame_time() == 0.25f);
        // Nothing below zero: time does not run backwards.
        rmp::ui::detail::set_test_frame_time(-1);
        CHECK(rmp::ui::detail::frame_time() == 0.0f);
        // Outside test mode it is the game's clock, whatever a test set.
        rmp::ui::detail::set_test_frame_time(0.25f);
        rmp::ui::detail::set_test_viewport(0, 0);
        rmp::app::detail::set_fixed_delta(STEP);
        (void)rmp::app::detail::step_delta();
        CHECK(rmp::ui::detail::frame_time() == STEP);
    }

    TEST_CASE_FIXTURE(Fixture, "a fixed step is still clamped by [app] max_delta") {
        rmp::app::detail::set_fixed_delta(1.0f);
        const float step = rmp::app::detail::step_delta();
        if (RMP_MAX_DELTA > 0) {
            CHECK(step == doctest::Approx(RMP_MAX_DELTA));
        } else {
            CHECK(step == 1.0f);
        }
        CHECK(rmp::app::detail::frame_delta() == step);
    }

    TEST_CASE("a reading that is no number of seconds is no time at all") {
        // tests/property/app_prop.cpp's counterexamples: NaN under a ceiling
        // of 1 was NaN, and NaN steps make every position they touch NaN; and
        // +inf with the ceiling off was +inf.
        using rmp::app::detail::clamp_delta;
        const float nan = std::numeric_limits<float>::quiet_NaN();
        const float inf = std::numeric_limits<float>::infinity();
        CHECK(clamp_delta(nan, 1.0f) == 0.0f);
        CHECK(clamp_delta(nan, 0.0f) == 0.0f);
        CHECK(clamp_delta(-inf, 1.0f) == 0.0f);
        CHECK(clamp_delta(-STEP, 1.0f) == 0.0f);
        CHECK(clamp_delta(inf, 0.0f) == 0.0f);
        // A ceiling cuts +inf to itself, as it cuts any longer frame.
        CHECK(clamp_delta(inf, 0.05f) == 0.05f);
        CHECK(clamp_delta(3.0f, 0.05f) == 0.05f);
        // A ceiling that is no positive number of seconds is no ceiling.
        for (const float off : { 0.0f, -1.0f, nan, inf }) {
            CHECK(clamp_delta(3.0f, off) == 3.0f);
            CHECK(clamp_delta(STEP, off) == STEP);
            CHECK(clamp_delta(inf, off) == 0.0f);
        }
        // And inside the ceiling a reading is what it was.
        CHECK(clamp_delta(STEP, 0.05f) == STEP);
        CHECK(clamp_delta(0.05f, 0.05f) == 0.05f);
    }

    TEST_CASE_FIXTURE(Fixture,
                      "a fixed step that is no number of seconds is the real clock") {
        // set_fixed_delta(+inf) was a step of inf, which [app] max_delta then
        // cut to 0.05 a frame whatever the machine took; NaN is refused too.
        for (const float bad : { std::numeric_limits<float>::infinity(),
                                 std::numeric_limits<float>::quiet_NaN() }) {
            rmp::app::detail::set_fixed_delta(STEP);
            rmp::app::detail::set_fixed_delta(bad);
            CHECK(rmp::app::detail::step_delta() == 0.0f);
            CHECK(rmp::app::detail::frame_delta() == 0.0f);
        }
    }

    TEST_CASE_FIXTURE(Fixture, "0, or less, is the real clock -- no window, no time") {
        rmp::app::detail::set_fixed_delta(STEP);
        (void)rmp::app::detail::step_delta();
        rmp::app::detail::set_fixed_delta(0);
        CHECK(rmp::app::detail::step_delta() == 0.0f);
        CHECK(rmp::app::detail::frame_delta() == 0.0f);
        rmp::app::detail::set_fixed_delta(-1);
        CHECK(rmp::app::detail::step_delta() == 0.0f);
    }

    TEST_CASE_FIXTURE(Fixture,
                      "with no runner stepping, the frame is still timed -- a plain "
                      "raylib loop's menus fade and its notices go") {
        rmp::app::detail::forget_steps_for_tests();
        // The fixed step stands in for what raylib timed: there is no window.
        rmp::app::detail::set_fixed_delta(STEP);
        CHECK(rmp::app::detail::frame_delta() == STEP);
        CHECK(rmp::ui::detail::frame_time() == STEP);
        // Clamped as a step is.
        rmp::app::detail::set_fixed_delta(1.0f);
        if (RMP_MAX_DELTA > 0) {
            CHECK(rmp::app::detail::frame_delta() == doctest::Approx(RMP_MAX_DELTA));
        } else {
            CHECK(rmp::app::detail::frame_delta() == 1.0f);
        }
        // Once a runner steps, its number is the frame's, whatever the clock
        // says after it.
        rmp::app::detail::set_fixed_delta(STEP);
        (void)rmp::app::detail::step_delta();
        rmp::app::detail::set_fixed_delta(1.0f / 240);
        CHECK(rmp::app::detail::frame_delta() == STEP);
    }

    TEST_CASE_FIXTURE(Fixture, "the test seed is kept until it is taken back") {
        CHECK_FALSE(rmp::app::detail::test_seed().has_value());
        rmp::app::detail::set_test_seed(std::uint64_t{ 1 });
        CHECK(rmp::app::detail::test_seed() == std::optional<std::uint64_t>(1));
        rmp::app::detail::set_test_seed(std::nullopt);
        CHECK_FALSE(rmp::app::detail::test_seed().has_value());
    }

    TEST_CASE_FIXTURE(Fixture,
                      "the frame observer is told once a frame, and can be taken away") {
        int told = 0;
        rmp::app::detail::set_frame_observer([&told] { ++told; });
        rmp::app::detail::frame_ended();
        rmp::app::detail::frame_ended();
        CHECK(told == 2);
        rmp::app::detail::set_frame_observer({});
        rmp::app::detail::frame_ended();
        CHECK(told == 2);
    }
}

// ---------------------------------------------------------------------------
// The window's pace: minimized draws nothing and keeps moving; unfocused under
// [window] pause_unfocused stops the scenes, the clock and the sound.
// ---------------------------------------------------------------------------

namespace {

struct Window {
    bool minimized = false;
    bool focused = true;
};

Window &window() {
    static Window w;
    return w;
}

// What the scene on the stack was told, in order: S for _suspend, R for _resume.
std::string &said() {
    static std::string text;
    return text;
}

struct Watched : rmp::Scene {
    void _suspend() override { said() += "S"; }
    void _resume() override { said() += "R"; }
};

// A scene on the stack, a fake window and a fake sound device, and everything
// put back after: the pace, the stack, the audio.
struct Paced {
    Paced() {
        rmp::app::detail::reset_pace_for_tests();
        window() = {};
        rmp::app::detail::set_window_state_provider([](rmp::app::detail::WindowState &w) {
            w.minimized = window().minimized;
            w.focused = window().focused;
        });
        rmp::audio::detail::reset_for_tests();
        said().clear();
        rmp::scenes::detail::start(std::make_unique<Watched>());
        rmp::app::detail::set_fixed_delta(STEP);
    }
    ~Paced() {
        rmp::scenes::detail::shutdown();
        rmp::audio::detail::reset_for_tests();
        rmp::app::detail::reset_pace_for_tests();
        rmp::app::detail::set_fixed_delta(0);
        // raylib's window again: the provider outlived every Paced test, and
        // the "no provider" case below read this fake instead of raylib.
        rmp::app::detail::set_window_state_provider({});
    }
    Paced(const Paced &) = delete;
    Paced &operator=(const Paced &) = delete;

    // One frame as the runner takes it: the pace, then the step.
    static float frame() {
        rmp::app::detail::begin_pace();
        return rmp::app::detail::step_delta();
    }
};

// The real clock, faked: a time that only moves when the test says, a window
// that is open, and every wait recorded. Put back to raylib's after.
struct Clocked {
    Clocked() {
        rmp::app::detail::reset_pace_for_tests();
        rmp::app::detail::set_fixed_delta(0);
        reading.window = true;
        rmp::app::detail::set_clock_provider(
            [this](rmp::app::detail::ClockReading &r) { r = reading; },
            [this](double seconds) { waits.push_back(seconds); });
    }
    ~Clocked() {
        rmp::app::detail::set_clock_provider({}, {});
        rmp::app::detail::reset_pace_for_tests();
        rmp::app::detail::set_fixed_delta(0);
    }
    Clocked(const Clocked &) = delete;
    Clocked &operator=(const Clocked &) = delete;
    Clocked(Clocked &&) = delete;
    Clocked &operator=(Clocked &&) = delete;

    rmp::app::detail::ClockReading reading;
    std::vector<double> waits;
};

} // namespace

TEST_SUITE("app: the window's pace") {
    TEST_CASE_FIXTURE(Paced, "a focused window updates and draws, and nothing is held") {
        CHECK(frame() == STEP);
        const rmp::app::detail::Pace p = rmp::app::detail::pace();
        CHECK(p.update);
        CHECK(p.draw);
        CHECK(said().empty());
        CHECK_FALSE(rmp::audio::detail::paused_all());
    }

    TEST_CASE_FIXTURE(Paced, "minimized: the world moves and nothing is drawn") {
        window().minimized = true;
        window().focused = false;
        CHECK(frame() == STEP);
        CHECK(rmp::app::detail::pace().update);
        CHECK_FALSE(rmp::app::detail::pace().draw);
        // pause_unfocused is off: no pause, no suspend, the music goes on.
        CHECK(said().empty());
        CHECK_FALSE(rmp::audio::detail::paused_all());
        window() = {};
        CHECK(frame() == STEP);
        CHECK(rmp::app::detail::pace().draw);
    }

    TEST_CASE_FIXTURE(Paced, "unfocused without pause_unfocused changes nothing") {
        window().focused = false;
        CHECK(frame() == STEP);
        CHECK(rmp::app::detail::pace().update);
        CHECK(rmp::app::detail::pace().draw);
        CHECK(said().empty());
    }

    TEST_CASE_FIXTURE(Paced,
                      "pause_unfocused: the scene, the clock and the sound stop, once") {
        rmp::app::detail::set_pause_unfocused(true);
        CHECK(rmp::app::detail::pause_unfocused());
        CHECK(frame() == STEP);
        window().focused = false;
        CHECK(frame() == 0.0f);
        CHECK(rmp::app::detail::frame_delta() == 0.0f);
        CHECK_FALSE(rmp::app::detail::pace().update);
        // The last picture stays: it is still drawn.
        CHECK(rmp::app::detail::pace().draw);
        CHECK(said() == "S");
        CHECK(rmp::audio::detail::paused_all());
        // Still out of focus: no second suspend, the clock still stands.
        CHECK(frame() == 0.0f);
        CHECK(frame() == 0.0f);
        CHECK(said() == "S");
    }

    TEST_CASE_FIXTURE(Paced,
                      "back in focus: resumed, and the first step is 0, then real") {
        rmp::app::detail::set_pause_unfocused(true);
        window().focused = false;
        (void)frame();
        window().focused = true;
        CHECK(frame() == 0.0f); // no giant step on the way back
        CHECK(said() == "SR");
        CHECK_FALSE(rmp::audio::detail::paused_all());
        CHECK(rmp::app::detail::pace().update);
        CHECK(frame() == STEP);
        CHECK(frame() == STEP);
        CHECK(said() == "SR");
    }

    TEST_CASE_FIXTURE(Paced,
                      "minimized under pause_unfocused is a pause with nothing drawn") {
        rmp::app::detail::set_pause_unfocused(true);
        window().minimized = true; // a window that says it still has focus
        CHECK(frame() == 0.0f);
        CHECK_FALSE(rmp::app::detail::pace().update);
        CHECK_FALSE(rmp::app::detail::pace().draw);
        CHECK(said() == "S");
    }

    TEST_CASE_FIXTURE(Paced, "pause and resume of the sound are a pair, and idempotent") {
        rmp::audio::detail::pause_all();
        rmp::audio::detail::pause_all();
        CHECK(rmp::audio::detail::paused_all());
        rmp::audio::detail::resume_all();
        CHECK_FALSE(rmp::audio::detail::paused_all());
        rmp::audio::detail::resume_all();
        CHECK_FALSE(rmp::audio::detail::paused_all());
    }

    TEST_CASE_FIXTURE(Paced, "a skipped frame waits for nothing under a fixed step") {
        rmp::app::detail::frame_skipped(10.0); // would be ten seconds on the real clock
        CHECK(frame() == STEP);
        rmp::app::detail::frame_drawn();
        rmp::app::detail::frame_drawn();
        CHECK(frame() == STEP);
    }

    TEST_CASE("on the real clock a skipped frame waits, and the next step is timed by "
              "the clock") {
        rmp::app::detail::reset_pace_for_tests();
        rmp::app::detail::set_fixed_delta(0);
        (void)rmp::app::detail::step_delta();
        rmp::app::detail::frame_skipped(0.002);
        const float step = rmp::app::detail::step_delta();
        CHECK(std::isfinite(step));
        CHECK(step >= 0.0f);
        rmp::app::detail::frame_drawn();
        rmp::app::detail::frame_drawn();
        rmp::app::detail::reset_pace_for_tests();
    }

    TEST_CASE("on the real clock a skipped frame waits what it is told, and only there") {
        Clocked c;
        rmp::app::detail::frame_skipped(0.25);
        CHECK(c.waits == std::vector<double>{ 0.25 });
        rmp::app::detail::frame_skipped(0.0); // nothing to wait for
        rmp::app::detail::frame_skipped(-1.0);
        CHECK(c.waits.size() == 1);
        rmp::app::detail::set_fixed_delta(STEP); // a fixed step waits for nothing
        rmp::app::detail::frame_skipped(0.25);
        CHECK(c.waits.size() == 1);
        rmp::app::detail::set_fixed_delta(0);
        c.reading.window = false; // and nor does a run with no window
        rmp::app::detail::frame_skipped(0.25);
        CHECK(c.waits.size() == 1);
    }

    TEST_CASE("after a skipped frame the step is timed from the last one, until two "
              "frames are drawn") {
        Clocked c;
        c.reading.now = 10.0;
        (void)rmp::app::detail::step_delta(); // the mark: 10 s
        rmp::app::detail::frame_skipped(0.0);
        c.reading.now = 10.05;
        CHECK(rmp::app::detail::step_delta() == doctest::Approx(0.05f));
        rmp::app::detail::frame_drawn(); // one drawn: still the clock's
        c.reading.now = 10.08;
        CHECK(rmp::app::detail::step_delta() == doctest::Approx(0.03f));
        rmp::app::detail::frame_drawn(); // two: raylib's frame time again (0, headless)
        c.reading.now = 11.0;
        CHECK(rmp::app::detail::step_delta() == 0.0f);
    }

    TEST_CASE("a skipped frame before any step is raylib's frame, not the clock's") {
        // The mark is the last step's time, and before the first step there is
        // none: the clock's reading is not a step, however far it has gone.
        Clocked c;
        rmp::app::detail::frame_skipped(0.0);
        c.reading.now = 50.0;
        CHECK(rmp::app::detail::step_delta() == 0.0f); // raylib's, headless
        rmp::app::detail::frame_skipped(0.0); // now there is a mark: 50 s
        c.reading.now = 50.02;
        CHECK(rmp::app::detail::step_delta() == doctest::Approx(0.02f));
    }

    TEST_CASE("every step counts one frame") {
        const Clocked c; // the fake clock, for the test's length
        rmp::app::detail::set_fixed_delta(STEP);
        (void)rmp::app::detail::step_delta();
        const std::uint64_t first = rmp::app::detail::frame_number();
        CHECK(first > 0);
        for (std::uint64_t i = 1; i <= 3; ++i) {
            (void)rmp::app::detail::step_delta();
            CHECK(rmp::app::detail::frame_number() == first + i);
        }
    }

    TEST_CASE(
        "reset_pace_for_tests() leaves no pause, no hold and no first zero behind") {
        const Clocked c; // the fake clock, for the test's length
        rmp::app::detail::set_pause_unfocused(!rmp::app::detail::pause_unfocused());
        rmp::app::detail::set_window_state_provider(
            [](rmp::app::detail::WindowState &w) { w.focused = false; });
        rmp::app::detail::set_pause_unfocused(true);
        rmp::app::detail::begin_pace(); // paused: held
        rmp::app::detail::reset_pace_for_tests();
        CHECK(rmp::app::detail::pause_unfocused() == (RMP_WINDOW_PAUSE_UNFOCUSED != 0));
        rmp::app::detail::set_window_state_provider({});
        rmp::app::detail::set_fixed_delta(STEP);
        rmp::app::detail::begin_pace(); // focused: no edge out of a pause
        CHECK(rmp::app::detail::step_delta() == STEP);
        CHECK(rmp::app::detail::step_delta() == STEP);
        rmp::app::detail::set_fixed_delta(0);
    }

    TEST_CASE(
        "with no provider the state is raylib's: focused, not minimized, headless") {
        rmp::app::detail::reset_pace_for_tests();
        const rmp::app::detail::WindowState w = rmp::app::detail::window_state();
        CHECK_FALSE(w.minimized);
        CHECK(w.focused);
    }

    TEST_CASE("an empty stack is suspended and resumed without a scene") {
        rmp::scenes::detail::suspend_top();
        rmp::scenes::detail::resume_top();
        CHECK_FALSE(rmp::scenes::detail::running());
    }
}

// ---------------------------------------------------------------------------
// The vsync watch (Omar, 2026-12-11): a game whose [window] vsync nothing
// waits for -- WSLg, a remote desktop -- drew as fast as it could, and what
// moved tore into bands. Seen 2026-12-11 on WSLg: a white box flashing as it
// moved, on GLFW and RGFW, X11 and Wayland, while every frame read back was
// drawn right.
// ---------------------------------------------------------------------------

namespace {

// The watch on a screen of the test's, every frame `frame` seconds long.
struct OnScreen {
    float frame = 0;
    int refresh = 60;
    std::vector<int> caps;

    OnScreen() {
        rmp::app::detail::reset_vsync_watch_for_tests();
        rmp::app::detail::reset_pace_for_tests();
        rmp::app::detail::set_fixed_delta(0);
        rmp::app::detail::set_vsync_provider(
            [this](rmp::app::detail::VsyncReading &r) {
                r.frame = frame;
                r.refresh = refresh;
            },
            [this](int fps) { caps.push_back(fps); });
    }
    ~OnScreen() {
        rmp::app::detail::reset_vsync_watch_for_tests();
        rmp::app::detail::reset_pace_for_tests();
    }
    OnScreen(const OnScreen &) = delete;
    OnScreen &operator=(const OnScreen &) = delete;
};

// Frames drawn, each one handed to the watch, as draw_frame() does.
void draw_frames(int frames, bool asked = true) {
    for (int i = 0; i < frames; ++i) {
        rmp::app::detail::frame_drawn();
        rmp::app::detail::watch_vsync(asked);
    }
}

constexpr int WATCHED_FRAMES =
    rmp::app::detail::VSYNC_WARMUP + rmp::app::detail::VSYNC_SAMPLES;

} // namespace

TEST_SUITE("app: the vsync watch") {
    TEST_CASE("frames under half a refresh are a vsync nobody waits for") {
        const std::vector<float> fast(31, 0.002F);
        CHECK(rmp::app::detail::vsync_cap(fast, 60) == 60);
        CHECK(rmp::app::detail::vsync_cap(fast, 144) == 144);
        // At the refresh, or slower: vsync is working, or the game is heavy.
        const std::vector<float> paced(31, 1.0F / 60);
        CHECK(rmp::app::detail::vsync_cap(paced, 60) == 0);
        const std::vector<float> heavy(31, 0.04F);
        CHECK(rmp::app::detail::vsync_cap(heavy, 60) == 0);
        // A 144 Hz screen that waits: 6.9 ms is not under 3.5.
        const std::vector<float> at_144(31, 1.0F / 144);
        CHECK(rmp::app::detail::vsync_cap(at_144, 144) == 0);
        // Exactly half a refresh is not under it.
        const std::vector<float> half(31, 0.5F / 60);
        CHECK(rmp::app::detail::vsync_cap(half, 60) == 0);
    }

    TEST_CASE("the median decides, not a few frames either way") {
        std::vector<float> mostly_paced(31, 1.0F / 60);
        for (int i = 0; i < 15; ++i) mostly_paced[static_cast<std::size_t>(i)] = 0.001F;
        CHECK(rmp::app::detail::vsync_cap(mostly_paced, 60) == 0);
        std::vector<float> mostly_fast(31, 0.001F);
        for (int i = 0; i < 15; ++i) mostly_fast[static_cast<std::size_t>(i)] = 0.5F;
        CHECK(rmp::app::detail::vsync_cap(mostly_fast, 60) == 60);
    }

    TEST_CASE("an unknown screen, no frames, or no number decide nothing") {
        const std::vector<float> fast(31, 0.002F);
        CHECK(rmp::app::detail::vsync_cap(fast, 0) == 0);
        CHECK(rmp::app::detail::vsync_cap(fast, -60) == 0);
        CHECK(rmp::app::detail::vsync_cap({}, 60) == 0);
        const std::vector<float> nan(31, std::numeric_limits<float>::quiet_NaN());
        CHECK(rmp::app::detail::vsync_cap(nan, 60) == 0);
        const std::vector<float> negative(31, -0.01F);
        CHECK(rmp::app::detail::vsync_cap(negative, 60) == 0);
    }

    TEST_CASE("a game nothing paces is capped at the screen's rate, once") {
        OnScreen w;
        w.frame = 0.0015F;
        draw_frames(WATCHED_FRAMES - 1);
        CHECK(w.caps.empty()); // one sample short
        CHECK(rmp::app::detail::vsync_capped() == 0);
        draw_frames(1);
        REQUIRE(w.caps.size() == 1);
        CHECK(w.caps[0] == 60);
        CHECK(rmp::app::detail::vsync_capped() == 60);
        draw_frames(WATCHED_FRAMES * 3); // decided: it never asks again
        CHECK(w.caps.size() == 1);
    }

    TEST_CASE("a game the screen paces is left alone, and stays left alone") {
        OnScreen w;
        w.frame = 1.0F / 60;
        draw_frames(WATCHED_FRAMES);
        CHECK(w.caps.empty());
        CHECK(rmp::app::detail::vsync_capped() == 0);
        w.frame = 0.001F; // decided already: later frames change nothing
        draw_frames(WATCHED_FRAMES);
        CHECK(w.caps.empty());
    }

    TEST_CASE("not asked, under a fixed step, or on a screen of no known rate: no cap") {
        {
            OnScreen w;
            w.frame = 0.001F;
            draw_frames(WATCHED_FRAMES * 2, false); // [window] fps set, or the web
            CHECK(w.caps.empty());
        }
        {
            OnScreen w;
            w.frame = 0.001F;
            rmp::app::detail::set_fixed_delta(1.0F / 60); // the e2e driver, the smoke run
            draw_frames(WATCHED_FRAMES * 2);
            CHECK(w.caps.empty());
            rmp::app::detail::set_fixed_delta(0);
        }
        {
            OnScreen w;
            w.frame = 0.001F;
            w.refresh = 0; // PLATFORM=Memory, a screen that says nothing
            draw_frames(WATCHED_FRAMES);
            CHECK(w.caps.empty());
            CHECK(rmp::app::detail::vsync_capped() == 0);
        }
    }

    TEST_CASE("a frame timed across a skipped one starts the count again") {
        OnScreen w;
        w.frame = 0.001F;
        draw_frames(WATCHED_FRAMES - 1);
        rmp::app::detail::frame_skipped(0); // minimized: no wait under the test
        draw_frames(1); // the first frame after it: raylib timed it across the skip
        CHECK(w.caps.empty());
        draw_frames(WATCHED_FRAMES - 1);
        CHECK(w.caps.empty());
        draw_frames(2);
        CHECK(w.caps.size() == 1);
    }
}
