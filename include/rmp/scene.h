#pragma once
// ---------------------------------------------------------------------------
// rmp/scene.h — a scene, and the navigation between scenes.
//
// A scene is a self-contained context of state, update and presentation that
// can be entered, left, suspended and resumed. A main menu is a scene, a level
// is a scene, a pause overlay is a scene.
//
//     class MainMenuScene : public rmp::Scene {
//         void _draw() override {
//             rmp::ui::begin();
//             if (rmp::ui::button("Play")) rmp::Scene::change<GameScene>();
//             if (rmp::ui::button("Quit")) rmp::app::quit();
//             rmp::ui::end();
//         }
//     };
//
// THE UNDERSCORE IS THE ACCESS RULE, and it is worth knowing because it holds
// across the whole framework: `_name` is a method on YOUR type that WE call.
// You override it and never call it. (`on_name` is the other half: a function
// you hand us, like an object's on_click().)
//
// The navigation functions are static because navigation is a service, not a
// property of any one scene: `rmp::Scene::change<GameScene>()` reads the same
// from inside a scene, from a callback, or from anywhere else. That the same
// class is both the base to inherit and the service to call is deliberate, and
// it is what makes both spellings in the design docs compile.
// ---------------------------------------------------------------------------

#include <raylib.h> // Color, and BLANK for the default background
#include <rmp/config.h>
#include <rmp/object.h> // rmp::Object and rmp::ObjectOptions, for spawn()
#include <rmp/tilemap.h> // rmp::Tilemap -- `map` is a field of every scene

// <memory> for std::unique_ptr: spawn() and the three navigation functions
// make what they hand over with std::make_unique and move it into the
// framework, so it is owned from the moment it exists. rmp/object.h, above,
// already brings it in. <utility> for std::forward, which passes the
// constructor arguments of change(), push() and replace() through.
#include <memory> // std::unique_ptr: what spawn() and the transitions hand over
#include <span> // raycast_all() writes into the caller's array
#include <utility>

// <type_traits> for the two static_asserts that make spawn<T>() say something
// useful instead of erroring inside the template. Measured on this machine:
// 12 ms against an empty file's 28 ms baseline, which is to say free.
#include <type_traits>

namespace rmp {

// ---------------------------------------------------------------------------
// The camera
//
// Owned by the scene, because the framing is a property of the context and not
// of any one object. Four things in this framework depend on it -- the default
// `bounds`, rmp::input::pointer() in world units, the hit test behind on_click,
// and rmp::behavior::Parallax -- and they all read it from here.
//
//     camera.follow = player.handle();
//     camera.limits = map.bounds();     // never shows the void outside the map
//
// It starts centred on the design resolution ([window] width x height), so a
// scene that never mentions it draws exactly where it always did: at that size
// the camera is the identity. `position` is the CENTRE of what is visible.
//
// On a window of another size it fits the world the way [window] stretch says
// (rmp::app::stretch()): under LETTERBOX and EXPAND the design is scaled into
// the window before `zoom` is applied, so `zoom = 2` is twice as big as the
// stretch drew it, and view(), to_world() and the pointer follow. Under NONE a
// bigger window shows more of the world at 1:1, as it always did.
//
// The app opens it around the map and the objects and closes it before
// Scene::_draw(), which is why rmp::ui inside _draw() does not drift with the
// view. Under LETTERBOX the map and the objects are also cut to the game's
// area, so the bars keep the clear colour. To draw in world units yourself:
// BeginMode2D(camera.raylib()).
//
// Two details that are written wrong by hand more often than not:
//   - `limits` win over `follow`: when the player nears the edge of the map
//     the camera stops and the player keeps going, instead of a black strip.
//   - Smoothing is a rate with delta in the exponent, not a lerp per frame,
//     and shake is a separate offset that decays on its own and never touches
//     `position`. Both are explained where they are declared below.
//
// A number that is not finite -- NaN or an infinity, the mark of a division by
// zero somewhere in the game -- in a field below, an argument of shake() or
// the position of the object it follows never reaches what it draws or where
// it is: the camera uses the safe value the field names, and says so once in
// the log ([dev] strict stops a debug build there).
// ---------------------------------------------------------------------------
class Camera {
public:
    // The world point at the centre of the view. While `follow` has a target
    // the camera writes it every frame, and `limits` clamp it. One that is not
    // a finite number goes back to the middle of the design -- or to the
    // target it follows -- on the next frame.
    Vector2 position{ RMP_WINDOW_WIDTH / 2.0f, RMP_WINDOW_HEIGHT / 2.0f };
    // 2 = everything twice as big, on top of the stretch. From 1/1024 to 1024:
    // past either end it stops there, and one that is not a positive number
    // is 1.
    float zoom = 1.0f;
    // Degrees, clockwise, like raylib's Camera2D. Not a number: unturned.
    float rotation = 0;

    // Follow this object: every frame, after it has moved, the camera centres
    // on it. Empty = the camera stays where you left it. A handle, so a target
    // that dies simply stops being followed. A target whose position is not a
    // finite number is waited for: not followed on that axis until it is.
    Handle<Object> follow;

    // How fast `follow` catches up, per second. 0 = it snaps, which is the
    // default and what every one-screen game wants. 5 is a gentle drift, 20
    // is nearly a snap. It is a RATE and not a lerp factor per frame: the
    // camera covers the same fraction of the distance in a second whether that
    // second was 30 frames or 144, because delta is in the exponent --
    // 1 - exp(-smoothing * delta). The per-frame `position += (target -
    // position) * 0.1` that every tutorial writes follows twice as fast at 120
    // Hz as at 60, which is the bug this exists to not have.
    //
    // A NEW target is snapped to, not glided to: a level that opens with the
    // camera drifting in from the middle of the screen is the other half of
    // the same classic bug. An infinite rate snaps too, and so does one that
    // is negative or not a number.
    float smoothing = 0;

    // Never show outside this rectangle, in world units. One axis at a time:
    // a zero width or a zero height means "unbounded on that axis", so a
    // runner pins y with `{ 0, 0, 0, RMP_WINDOW_HEIGHT }` and follows x freely.
    // Empty = no limits. A limit narrower than the view centres the view on it.
    // Applied AFTER the smoothing, so a smoothed camera still never shows the
    // void past the edge of the level. An axis whose edge or size is not a
    // finite number is unbounded.
    Rectangle limits{};

    // Shake the view: up to `strength` world units, fading to nothing over
    // `seconds`. A hit, an explosion, a landing.
    //
    // The shake NEVER TOUCHES `position` or `view()`: it is an offset applied
    // only to what is drawn, raylib() and the two conversions that go with it.
    // So an object clamped to the view does not jitter, and the camera is
    // exactly where it was when the shake ends -- nothing to restore. And a
    // click during a shake still lands on what is under the pointer, because
    // to_world() converts through the same shaken camera that drew it. The
    // drawn view is clamped to `limits` like the position is, so a shake near
    // the edge of the level shakes inwards and never shows the void.
    //
    // Shaking again while a shake is running keeps the STRONGER of the two --
    // measured against what the running one is doing now, not what it
    // started at -- rather than adding them, so a burst of hits cannot build
    // a shake that throws the screen across the room. A short strong hit on
    // a long shake lasts at least as long as the long one had left. A
    // strength or duration that is not a positive finite number is ignored,
    // and one that is not a finite number at all is said once.
    void shake(float strength, float seconds = 0.3f);

    // How far the shake asks to move the view right now; {0,0} when still.
    // Near a limit less of it shows: raylib() clamps the result.
    [[nodiscard]] Vector2 shake_offset() const { return _shake_now; }

    // What is visible, in world units, ignoring rotation: the game's area of
    // the window divided by the zoom and the stretch's scale. The window under
    // NONE; the design under LETTERBOX, whatever the window; under EXPAND the
    // design and more, the way the window is longer than the design's shape --
    // taller on a 4:3 monitor, wider on a 21:9 one.
    [[nodiscard]] Rectangle view() const;
    [[nodiscard]] Vector2 to_screen(Vector2 world) const;
    [[nodiscard]] Vector2 to_world(Vector2 screen) const;

    // The raylib camera this is, for BeginMode2D() in your own drawing. The
    // stretch is in it: `offset` is the middle of the game's area, and `zoom`
    // is this zoom times the stretch's scale.
    [[nodiscard]] Camera2D raylib() const;

    // Called by the scene once per frame after the objects have moved: apply
    // `follow` with its smoothing, then `limits`, then advance the shake.
    // `delta` is the one the scene was handed -- never GetFrameTime(), which
    // tools/seam_check.sh rejects anywhere but the clock's own seam. Public so
    // a test can drive it with an exact delta; not for a game.
    void detail_settle(float delta);

private:
    // The object followed last frame, so a CHANGE of target snaps rather than
    // glides. Compared by handle, so a target that dies and whose slot is
    // reused by something else is correctly a new target.
    Handle<Object> _followed;

    float _shake_strength = 0;
    float _shake_seconds = 0;
    float _shake_elapsed = 0;
    Vector2 _shake_now{};
};

// A screen of the game -- a main menu, a level, a pause overlay -- with its own
// objects, `map` and `camera`. Derive from it and override the hooks you need.
//
// The app keeps scenes on a stack: the top one runs, and the ones below it run,
// draw and hear input as far as updates_below, draws_below and input_below let
// them. The static functions -- change(), push(), replace(), pop(), current(),
// depth() -- are that stack, and work from anywhere.
class Scene {
public:
    Scene() = default;
    virtual ~Scene() = default;

    // Scenes live in the stack and are moved around by pointer. Copying one
    // would give two objects that both think they are in the stack.
    Scene(const Scene &) = delete;
    Scene &operator=(const Scene &) = delete;

    // -----------------------------------------------------------------------
    // What you override
    //
    // Every one of them has an empty implementation, so a scene that only draws
    // overrides only _draw().
    // -----------------------------------------------------------------------

    // Once, when the scene enters the stack. The window exists by now, so this
    // is where assets load.
    virtual void _ready() {}

    // Once, when it leaves for good. Not called for a suspend — see _suspend.
    //
    // It is `_end` and not `_exit` because exit() is a POSIX function, and a
    // member called exit() in a class the user writes is a name that shadows it
    // in a way nobody enjoys debugging.
    virtual void _end() {}

    // The scene stops being updated for a while, and later starts again: a
    // scene was pushed on top of it and came off again, or -- for the scene on
    // top, under [window] pause_unfocused -- the window lost its focus and got
    // it back. The scene is still alive and still owns everything it owned.
    virtual void _suspend() {}
    virtual void _resume() {}

    // Every frame, bottom of the stack upwards, skipping whatever the scene
    // above freezes. `delta` is seconds since the last frame.
    virtual void _update(float delta) { (void)delta; }

    // Every frame, in SCREEN SPACE. The app closes the camera before calling
    // this, so rmp::ui inside it cannot drift with the view — a pause menu
    // stays where it is while the player moves. To draw in world coordinates,
    // open the camera yourself for the few lines that need it.
    virtual void _draw() {}

    // -----------------------------------------------------------------------
    // What this scene lets through to whatever is underneath it.
    //
    // The defaults ARE a pause menu: push a scene with none of these touched
    // and the world below freezes, stays visible, and stops receiving input.
    // That is why a pause scene in this framework writes no policy at all.
    // -----------------------------------------------------------------------
    bool updates_below = false; // the scene below keeps running
    bool draws_below = true; // the scene below stays on screen
    bool input_below = false; // the scene below still sees input

    // The colour the frame is cleared with. BLANK means "the theme's", which is
    // what almost every scene wants. Only the LOWEST drawing scene's choice is
    // used: the ones above it are drawn over what is already there.
    Color background = BLANK;

    // The world's gravity, in units per second squared, pointing down the way
    // everyone expects. It belongs to the scene and not to each object because
    // direction and magnitude are a property of the world; each object then
    // says how much of it applies to it, through Object::gravity_scale, which
    // is 0 by default. Nothing falls until something asks to.
    Vector2 gravity{ 0, 980 };

    // The level, designed in LDtk or in Tiled (rmp/tilemap.h says which reads
    // what). A field and not something you draw:
    //
    //     map = rmp::assets::load_map("world.ldtk");
    //
    // and the scene draws it underneath everything, stops a solid object that
    // moves at its solid cells, and `object.bounds` left empty comes to mean
    // THE MAP'S bounds rather than the view's. An empty map costs nothing, and
    // a menu scene simply never touches it.
    //
    // That is what turns the editor from a file format into the place you
    // design the level: you put the enemies in it and they turn up in the game.
    Tilemap map;

    // The framing. See rmp::Camera above; a scene that never touches it draws
    // in screen units, exactly as before it existed.
    Camera camera{};

    // -----------------------------------------------------------------------
    // Objects.
    //
    // spawn<T>() default-constructs T, applies the options, puts it in this
    // scene and calls its _ready(). T only has to be default-constructible --
    // there is no `using Object::Object;` and no forwarding constructor to
    // write, which is the usual toll for this pattern. Whatever your type needs
    // goes in its fields or in its _ready().
    //
    // It returns T&, and that reference is good for the whole frame you got it
    // in, because destruction is deferred to the end of the frame:
    //
    //     auto &bullet = spawn({ .position = muzzle });
    //     bullet.velocity = aim * 900;
    //
    // Kept across frames it can dangle. That is what rmp::Handle is for.
    //
    // Inside an rmp::behavior::Spawner's on_spawn, a spawn past its max_alive
    // comes back INERT: an object to write to that is never added, drawn or
    // updated, whose _ready() never runs, and whose alive() is false.
    // -----------------------------------------------------------------------
    template <class T = Object> T &spawn(const ObjectOptions &options = {}) {
        static_assert(std::is_base_of_v<Object, T>,
                      "spawn<T>() needs a type derived from rmp::Object");
        static_assert(
            std::is_default_constructible_v<T>,
            "spawn<T>() default-constructs T; give it a default constructor and "
            "put the rest in fields or in _ready()");
        // Owned from the first line: the scene's storage takes the unique_ptr,
        // and what the caller gets back is a reference into it.
        std::unique_ptr<T> made = std::make_unique<T>();
        T &ref = *made;
        detail_spawn(std::move(made), options);
        // `ref` names the object, which the scene now keeps: not the local
        // unique_ptr that carried it there, which is what cppcheck sees.
        // cppcheck-suppress returnReference ; the scene owns what `ref` names
        return ref;
    }

    // Same as object.destroy(). Deferred: it stops updating and drawing at
    // once, and the memory goes after the frame. Twice is harmless.
    void destroy(Object &object);

    // How many live objects this scene has. Objects destroyed earlier in this
    // frame are already not counted.
    [[nodiscard]] int object_count() const;

    // -----------------------------------------------------------------------
    // Raycasting
    //
    // See the block above RayQuery in rmp/object.h for what it is for and why
    // it walks the collision grid instead of the object list.
    //
    //     if (auto hit = raycast(muzzle, muzzle + aim * 400)) { ... }
    //     auto hit = raycast({ .from = muzzle, .to = target,
    //                          .mask = layer::ENEMY, .ignore = self.handle() });
    // -----------------------------------------------------------------------
    [[nodiscard]] RayHit raycast(Vector2 from, Vector2 to) const;
    [[nodiscard]] RayHit raycast(const RayQuery &query) const;

    // Every hit along the ray, nearest first, as many as `out` holds. Returns
    // how many were written. Everything the ray passes through, for a piercing
    // shot or a line of sight that has to know what is in the way:
    //
    //     std::array<rmp::RayHit, 8> hits;
    //     const int n = raycast_all({ .from = a, .to = b }, hits);
    int raycast_all(const RayQuery &query, std::span<RayHit> out) const;

    // -----------------------------------------------------------------------
    // Navigation
    //
    // All of it is DEFERRED: these record what to do and return, and the change
    // happens at the end of the frame.
    //
    // That is not an optimisation. Half of these calls happen from inside the
    // very scene that is about to be destroyed — `if (button("Play"))
    // change<GameScene>()` sits in the _draw() of the menu that disappears.
    // Destroying it there is pulling the floor out from under the call stack,
    // and it is a bug that sometimes goes unnoticed on desktop and never does
    // on Android.
    //
    // Constructor arguments are forwarded, so data crosses a transition the way
    // data normally crosses into an object:
    //
    //     rmp::Scene::change<GameScene>(3, Difficulty::HARD);
    //
    // No std::any, no dictionary, no globals. If you want designated
    // initialisers, give the struct a name — change<GameScene>(GameScene::Start{
    // .level = 3 }) — because a braced list cannot deduce a type through a
    // variadic template. That is C++, not a decision of ours.
    // -----------------------------------------------------------------------

    // Clear the stack and go. Everything on it gets _end(), top down.
    template <class T, class... A> static void change(A &&...args) {
        detail_change(std::make_unique<T>(std::forward<A>(args)...),
                      rmp::detail::type_id<T>());
    }

    // Put one on top. What was there is suspended, not ended.
    template <class T, class... A> static void push(A &&...args) {
        detail_push(std::make_unique<T>(std::forward<A>(args)...),
                    rmp::detail::type_id<T>());
    }

    // Swap the top one only. What is underneath is untouched and stays
    // suspended — this is level 3 becoming level 4 without disturbing the
    // pause menu that put you there.
    template <class T, class... A> static void replace(A &&...args) {
        detail_replace(std::make_unique<T>(std::forward<A>(args)...),
                       rmp::detail::type_id<T>());
    }

    // Take the top one off and resume what was under it. Popping the last
    // scene is refused with a warning rather than leaving the app with nothing
    // to draw: on desktop that is a black window, and on iOS there is no way
    // to get back. Call rmp::app::quit() if leaving is what you meant.
    static void pop();

    // The top of the stack. Never null while the app is running.
    static Scene &current();

    // How many scenes are on the stack.
    static int depth();

private:
    // The non-template halves, so that the templates above stay three lines
    // and the stack itself is compiled once, in src/rmp/scene/scene.cpp.
    //
    // Each TAKES OWNERSHIP of `next`: the template above makes it with
    // std::make_unique and moves it in on the same line, so no caller ever
    // holds it.
    // The type tag is what lets the same scene asked for twice in one frame --
    // two end conditions firing together, which Invaders did -- be pushed
    // once: detail::type_id<T>(), a number per type with no RTTI, the same one
    // that tells behaviors apart.
    static void detail_change(std::unique_ptr<Scene> next, int type);
    static void detail_push(std::unique_ptr<Scene> next, int type);
    static void detail_replace(std::unique_ptr<Scene> next, int type);

    // The non-template half of spawn(). TAKES OWNERSHIP of `owned`.
    void detail_spawn(std::unique_ptr<Object> owned, const ObjectOptions &options);
};

} // namespace rmp
