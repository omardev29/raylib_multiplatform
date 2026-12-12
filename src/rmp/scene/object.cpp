// ---------------------------------------------------------------------------
// The object storage, the integrator, the edge rules and the draw pass.
//
// The public surface is include/rmp/object.h. What lives here is the half the
// user never calls, and the reason that header can stay free of <vector> and
// <algorithm>: the storage, the passes and the sort are in here, so a file with
// an entity in it does not pay for them and this one pays once. (<memory> the
// header does include: a Callback's state and a behavior are shared_ptrs.)
//
// THE STORAGE, and why it is a vector of unique_ptr and not something cleverer.
//
// What is genuinely hard to change later is not the container, it is the
// contract: spawn() returns T&, that reference is good for the whole frame, and
// between frames you use a handle with a generation. That contract requires
// pointers to be stable within a frame, which rules out the one option that
// would be meaningfully faster -- a contiguous array of a concrete type, where
// growing moves everything and every reference dies. The API closes that door
// on purpose, because the price of opening it is that `auto &bullet = spawn()`
// stops being safe and all user code has to speak in handles.
//
// Inside what the contract allows, this is the obvious implementation, and the
// arithmetic says it is enough: 2 000 objects are 2 000 pointer chases a frame,
// and even if every one were a full cache miss (~100 ns) that is 200 us against
// a 16.6 ms budget -- 1.2 % of the frame. Per-type pools come when a real game
// measures a reason, and when they do, spawn() still returns T& and a handle is
// still index plus generation, so it is a commit inside src/rmp/ and nothing
// else.
// ---------------------------------------------------------------------------

#include <rmp/object.h>
#include <rmp/scene.h>

#include "../assets/animation_internal.h"
#include "../internal.h"
#include "object_internal.h"
#include "../tilemap/tilemap_internal.h" // smallest_cell, for the steps through the map

#include <algorithm>
#include <array>
#include <cmath>
#include <cstddef>
#include <cstdlib>
#include <memory>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <typeinfo>
#include <vector>

namespace rmp {

namespace {

struct Cell {
    std::unique_ptr<Object> object;
    // 0 is the "points at nothing" generation, so a default-constructed handle
    // is dead without anyone having to say so. Live slots start at 1 and the
    // number goes up every time the slot is freed, which is what makes a handle
    // to a dead object stay dead when the slot is reused.
    unsigned generation = 0;
    bool occupied = false;
};

// A vector and not an unordered_map keyed by Scene*, for two reasons that
// point the same way: iterating a hash map of POINTERS is nondeterministic --
// the order changes between runs with ASLR, and clang-tidy says so -- and the
// stack is three scenes deep on a bad day, so a linear scan over it is cheaper
// than hashing anyway.
struct SceneObjects {
    const Scene *scene = nullptr;
    std::vector<unsigned> indices;
};

// A few distinct layer masks and a small set of players cover the common case.
// Overflow always falls back to the full scan. Store references in scene order
// (including the first pickup itself), never positions or distances.
struct Collectors {
    unsigned mask = 0;
    std::array<Ref<const Object>, 32> members{};
    std::size_t count = 0;
};

struct MagnetRun {
    std::array<Collectors, 4> groups{};
    std::size_t used = 0;
    int reports = 0;
    bool requested = false;
    Ref<const Object> current;

    void clear() {
        used = 0;
        current = {};
    }

    bool can_reuse(const Object &self) {
        if (current != Ref<const Object>(self)) return false;
        const int now = rmp::detail::report_count();
        if (now == reports) return true;
        // A report sink can re-enter this very pickup, then change a layer.
        // Leave reuse disabled until the next object, even on the way back out.
        clear();
        reports = now;
        return false;
    }
};

// Every object, in one pool. The dot at every use says "file state".
struct {
    std::vector<Cell> slots;
    std::vector<unsigned> free_slots;
    std::vector<SceneObjects> by_scene;
    std::vector<unsigned> pending_free;
    // Scratch, reused every draw pass so the sort does not allocate every frame.
    std::vector<Object *> draw_order;
    // Every point at which the framework knows the world may have changed shape
    // or moved. See world_version() in object_internal.h for what reads it.
    unsigned world_version = 1;
    MagnetRun magnets;
#if defined(RMP_TEST_SCENE_WALKS)
    std::size_t scene_walks = 0;
#endif
} pool;

std::vector<unsigned> *indices_for(const Scene *scene) {
    for (SceneObjects &entry : pool.by_scene) {
        if (entry.scene == scene) return &entry.indices;
    }
    return nullptr;
}

std::vector<unsigned> &indices_for_or_add(const Scene *scene) {
    if (std::vector<unsigned> *found = indices_for(scene)) return *found;
    pool.by_scene.push_back(SceneObjects{ scene, {} });
    return pool.by_scene.back().indices;
}

Cell *slot_at(unsigned index) {
    if (index >= pool.slots.size()) return nullptr;
    return &pool.slots[index];
}

// The screen a test handed in with set_test_screen(), instead of the window.
// Zero is "none". The dot says "file state".
struct {
    float width = 0;
    float height = 0;
} test_screen;

// A Spawner's budgets while its on_spawn runs (objects::detail::begin_spawn_budget),
// and the inert objects a spawn past it handed back: the caller keeps a
// reference for the frame, as to any spawn, so they live until collect().
struct Budget {
    Ref<Scene> scene;
    int left = -1;
};
struct {
    std::vector<Budget> budgets; // the innermost last
    std::vector<std::unique_ptr<Object>> inert;
} spawning;

// What ObjectOptions says, on the object.
void take_options(Object &made, const ObjectOptions &options) {
    made.position = options.position;
    made.velocity = options.velocity;
    made.scale = options.scale;
    made.rotation = options.rotation;
    made.layer = options.layer;
    made.visible = options.visible;
    made.edges = options.edges;
    made.bounds = options.bounds;
    // `size` is shorthand and `shape` is the full form, so the full form wins.
    // Writing both is not an error: `{ .size = {12,12}, .shape = circle(6) }`
    // is a circle, because that is the one that says what it means.
    if (options.shape.kind != ShapeKind::NONE) {
        made.shape = options.shape;
    } else if (options.size.x > 0 || options.size.y > 0) {
        made.shape = rmp::rect(options.size);
    }
}

// The view, for an object whose `bounds` are empty. GetScreenWidth() is 0
// before a window exists, which is exactly the case tests/object_test.cpp runs
// in, so the design size from the .toml stands in. A test that cares about a
// specific rectangle sets `bounds` and does not depend on either.
Rectangle view_rect() {
    if (test_screen.width > 0 && test_screen.height > 0) {
        return Rectangle{ 0, 0, test_screen.width, test_screen.height };
    }
    auto w = static_cast<float>(GetScreenWidth());
    auto h = static_cast<float>(GetScreenHeight());
    if (w <= 0 || h <= 0) {
        w = static_cast<float>(RMP_WINDOW_WIDTH);
        h = static_cast<float>(RMP_WINDOW_HEIGHT);
    }
    return Rectangle{ 0, 0, w, h };
}

bool empty_rect(const Rectangle &r) { return r.width <= 0 || r.height <= 0; }

bool finite(Vector2 v) { return std::isfinite(v.x) && std::isfinite(v.y); }

// A box whose four edges are numbers: x, y, its size, and where it ends.
bool finite_box(const Rectangle &r) {
    return std::isfinite(r.x) && std::isfinite(r.y) && std::isfinite(r.width) &&
        std::isfinite(r.height) && std::isfinite(r.x + r.width) &&
        std::isfinite(r.y + r.height);
}

// One line for every way a motion stops being a number -- a NaN force, an
// impulse into infinity, a frame that would carry an object past FLT_MAX --
// keyed by which, because they are the same mistake seen from three places
// and the first of them is the one worth reading.
void refuse_motion(std::string_view what, Vector2 v) {
    const std::string key(what); // %s and the key want the NUL a view does not promise
    RMP_REPORT_ONCE_KEYED(key.c_str(),
                          "OBJECT: %s (%g, %g) would leave the object somewhere no float "
                          "can say; refused. A NaN here is usually a division by zero.",
                          key.c_str(), static_cast<double>(v.x),
                          static_cast<double>(v.y));
}

} // namespace

// ---------------------------------------------------------------------------
// Shapes
// ---------------------------------------------------------------------------

Shape rect(Vector2 size) {
    Shape s;
    s.kind = ShapeKind::RECTANGLE;
    s.size = size;
    return s;
}

Shape circle(float radius) {
    Shape s;
    s.kind = ShapeKind::CIRCLE;
    s.radius = radius;
    return s;
}

// ---------------------------------------------------------------------------
// Handles
// ---------------------------------------------------------------------------

namespace detail {

Ref<Object> resolve(unsigned index, unsigned generation) {
    if (generation == 0) return {};
    Cell *slot = slot_at(index);
    if (slot == nullptr || !slot->occupied) return {};
    if (slot->generation != generation) return {};
    // A handle goes false the moment destroy() is called, not when the memory
    // is finally released at the end of the frame. Anything else would let
    // `if (target)` pass and then hand back an object that has already had its
    // _end() run and is not being updated or drawn.
    if (slot->object == nullptr || !slot->object->alive()) return {};
    return Ref<Object>(*slot->object);
}

// One counter for every type_id<T>() in the program. An int, and it starts at
// 1, so a 0 in a record means "no type" without anyone having to say so.
int next_type_id() {
    static int last = 0;
    return ++last;
}

void report_empty_ref(int type) {
    RMP_REPORT_ONCE_KEYED(std::to_string(type).c_str(),
                          "OBJECT: an empty rmp::Ref was reached through * or -> -- a "
                          "get<B>() on an object with no B, or a Handle whose object is "
                          "gone. Nothing happened: it went to a stand-in. Ask first: "
                          "`if (auto b = object.get<B>())`, `if (handle)`.");
}

void no_stand_in(int type) {
    report_empty_ref(type);
    TraceLog(LOG_ERROR,
             "OBJECT: and its type has no default constructor, so there is "
             "no stand-in to give: the program ends here.");
    std::abort();
}

} // namespace detail

// Storage is declared in object_internal.h, so that src/rmp/scene/collision.cpp can
// reach the same private half without Object having to befriend every internal
// function by name.
Ref<Scene> Storage::spawned_in(const Object &object) { return object.spawned_in(); }

Vector2 Storage::take_force(Object &object) { return object.take_force(); }

Vector2 Storage::previous_position(const Object &object) {
    return object.previous_position();
}

void Storage::remember_position(Object &object) { object.remember_position(); }

void Storage::notify_collision(Object &self, Object &other) {
    self.notify_collision(other);
}

void Storage::notify_click(Object &self) { self.notify_click(); }

void Storage::notify_drag(Object &self, Vector2 moved) { self.notify_drag(moved); }

bool Storage::has_pointer_callback(const Object &object) {
    return object.has_pointer_callback();
}

bool Storage::entered_bounds(const Object &object) { return object.entered_bounds(); }
void Storage::set_entered_bounds(Object &object, bool entered) {
    object.set_entered_bounds(entered);
}

void Storage::make_inert(Object &object) { object.make_inert(); }

int Storage::behavior_slot(const Object &object) { return object.behavior_slot(); }

void Storage::set_behavior_slot(Object &object, int slot) {
    object.set_behavior_slot(slot);
}

// ---------------------------------------------------------------------------
// Object's private half, which Storage above forwards to
// ---------------------------------------------------------------------------

void Object::attach(Scene &scene, unsigned index, unsigned generation, Vector2 at) {
    _scene = Ref<Scene>(scene);
    _index = index;
    _generation = generation;
    _alive = true;
    // Not {0,0}. The swept test reads the difference between this and the
    // current position, so a brand new object at (900, 400) would look like it
    // had crossed the whole world this frame -- and in a scene full of them,
    // every swept box would span from the origin and they would all "collide"
    // near it. Found by the differential test, which is the one place a wrong
    // answer of that shape cannot hide.
    _previous_position = at;
}

Vector2 Object::take_force() {
    const Vector2 force = _pending_force;
    _pending_force = Vector2{ 0, 0 };
    return force;
}

Vector2 Object::previous_position() const { return _previous_position; }

void Object::remember_position() { _previous_position = position; }

void Object::notify_collision(Object &other) { _collision_handler(*this, other); }

void Object::notify_click() { _click_handler(*this); }

void Object::notify_drag(Vector2 moved) { _drag_handler(*this, moved); }

bool Object::has_pointer_callback() const {
    return static_cast<bool>(_click_handler) || static_cast<bool>(_drag_handler);
}

int Object::behavior_slot() const { return _behavior_slot; }

void Object::set_behavior_slot(int slot) { _behavior_slot = slot; }

bool Object::entered_bounds() const { return _entered_bounds; }

void Object::set_entered_bounds(bool entered) { _entered_bounds = entered; }

void Object::make_inert() { _alive = false; }

// ---------------------------------------------------------------------------
// Object
// ---------------------------------------------------------------------------

void Object::apply_force(Vector2 force) {
    // Refused whole when it is not a number, or when what has built up this
    // frame stops being one: a NaN pushed into the accumulator came out as the
    // velocity at the end of the frame, and from there it was the position.
    const Vector2 total{ _pending_force.x + force.x, _pending_force.y + force.y };
    if (!finite(total)) {
        refuse_motion("apply_force", force);
        return;
    }
    _pending_force = total;
}

void Object::apply_impulse(Vector2 impulse) {
    const float m = mass > 0 ? mass : 1.0f;
    const Vector2 after{ velocity.x + impulse.x / m, velocity.y + impulse.y / m };
    // The same refusal, at once: an impulse IS the velocity it leaves.
    if (!finite(after)) {
        refuse_motion("apply_impulse", impulse);
        return;
    }
    velocity = after;
}

Rectangle Object::world_bounds() const {
    // A sheet wins over a loose texture, the same way it does when drawing.
    if (sprite.sheet.valid()) {
        const SheetData &data = sprite.sheet.raw();
        const float w =
            (sprite.size.x > 0 ? sprite.size.x : static_cast<float>(data.width)) *
            scale.x;
        const float h =
            (sprite.size.y > 0 ? sprite.size.y : static_cast<float>(data.height)) *
            scale.y;
        return Rectangle{ position.x - sprite.origin.x * w,
                          position.y - sprite.origin.y * h, w, h };
    }
    // The sprite wins, the same way it wins when drawing.
    if (sprite.texture.valid()) {
        float w = sprite.size.x;
        float h = sprite.size.y;
        if (w <= 0 || h <= 0) {
            const Texture2D &tex = sprite.texture;
            w = sprite.source.width > 0 ? sprite.source.width
                                        : static_cast<float>(tex.width);
            h = sprite.source.height > 0 ? sprite.source.height
                                         : static_cast<float>(tex.height);
        }
        w *= scale.x;
        h *= scale.y;
        // `origin` is normalised, so this is where the picture actually lands.
        return Rectangle{ position.x - sprite.origin.x * w,
                          position.y - sprite.origin.y * h, w, h };
    }
    switch (shape.kind) {
        case ShapeKind::RECTANGLE: {
            // A mirrored scale, or a negative size, is still a size -- the box
            // the drawing covers and the collider collides as. Signed, it was a
            // box of negative width, which Edge::CLAMP read backwards.
            const float w = std::fabs(shape.size.x * scale.x);
            const float h = std::fabs(shape.size.y * scale.y);
            return Rectangle{ position.x + shape.offset.x - w / 2,
                              position.y + shape.offset.y - h / 2, w, h };
        }
        case ShapeKind::CIRCLE: {
            // ONE axis for both, because a circle scaled unevenly would be an
            // ellipse and this layer has no ellipses. The box used to be the
            // ellipse's -- width from x and height from y -- so a coin squashed
            // for a squash-and-stretch effect drew one size, collided at a
            // second and reported a third, and Edge::CLAMP (which reads this)
            // stopped it short of the floor with nothing to explain why. And a
            // negative radius is a disc that size, as the collider's is: signed,
            // the box ran backwards and Edge::CLAMP read it the wrong way round.
            const float d = std::fabs(shape.radius) * 2 * circle_scale(scale);
            return Rectangle{ position.x + shape.offset.x - d / 2,
                              position.y + shape.offset.y - d / 2, d, d };
        }
        case ShapeKind::NONE:
        default:
            // A logic object with neither is a point, and a point is a
            // perfectly good thing to clamp or wrap.
            return Rectangle{ position.x, position.y, 0, 0 };
    }
}

Object::~Object() {
    // The object may never have been through destroy() -- a stack variable, a
    // member of a scene, a test's object. Its behaviors are heap-allocated and
    // the engine holds a record for it, and this is the last moment either can
    // be given back. Idempotent: after destroy() there is nothing left to do.
    objects::detail::release_behaviors(*this);
}

Scene &Object::scene() const {
    if (_scene) return *_scene;
    // A member, a local, a test's object: nothing spawned it. A reference has
    // to refer to something, and the scene on top is the nearest thing to
    // what was meant -- and with no app running, Scene::current() says so too.
    RMP_REPORT_ONCE("OBJECT: scene() on an object no scene spawned; answering "
                    "Scene::current(). Make it with spawn() to give it one.");
    return Scene::current();
}

void Object::destroy() {
    if (!_alive) return; // twice is harmless, and happens
    _alive = false;
    _end();
    // After the object's own _end, for the same reason a scene's objects go
    // after the scene's: the thing being torn down gets to speak first, while
    // everything it owns is still there.
    objects::detail::release_behaviors(*this);
    // Generation 0 is "points at nothing", so an object carrying it was never
    // spawned and owns no slot. Releasing _index anyway frees SLOT ZERO --
    // whoever the scene happens to have put there -- and the game goes on
    // holding a reference to memory that has been handed back. It is reachable
    // from anything holding a plain rmp::Object: a member, a local, a test.
    if (_generation == 0) return;
    objects::detail::mark_for_release(_index);
}

// ---------------------------------------------------------------------------
// Scene's half
// ---------------------------------------------------------------------------

Object &Scene::detail_spawn(std::unique_ptr<Object> owned, const ObjectOptions &options) {
    Object *made = owned.get(); // non-owning; the slot below takes `owned`
    // Past a Spawner's max_alive, inside its on_spawn: inert (issue #92). The
    // caller gets an object to write to; nothing is added, drawn or readied.
    if (!spawning.budgets.empty() && spawning.budgets.back().scene == Ref<Scene>(*this)) {
        int &left = spawning.budgets.back().left;
        if (left == 0) {
            take_options(*made, options);
            Storage::make_inert(*made);
            spawning.inert.push_back(std::move(owned));
            return *spawning.inert.back();
        }
        if (left > 0) --left;
    }
    unsigned index = 0;
    if (!pool.free_slots.empty()) {
        index = pool.free_slots.back();
        pool.free_slots.pop_back();
    } else {
        pool.slots.emplace_back();
        index = static_cast<unsigned>(pool.slots.size() - 1);
    }

    Cell &slot = pool.slots[index];
    slot.occupied = true;
    // Never 0 again once a slot has been used, and the `if` is what makes that
    // true rather than nearly true: the counter is 32 bits and a slot reused a
    // thousand times a second reaches the end in about seven weeks. Landing on
    // 0 while the slot is OCCUPIED makes every handle to a live object resolve
    // to nullptr, with nothing logged and nothing to see.
    slot.generation += 1;
    if (slot.generation == 0) slot.generation = 1;
    slot.object = std::move(owned);

    made->attach(*this, index, slot.generation, options.position);
    take_options(*made, options);

    indices_for_or_add(this).push_back(index);
    objects::detail::bump_world_version();
    made->_ready();
    // The object as the scene keeps it, read again: _ready() may have spawned
    // and moved the slots, never this object.
    return *pool.slots[index].object;
}

void Scene::destroy(Object &object) {
    // The scene is not needed to do the work -- object.destroy() is the whole
    // of it -- but it is needed to notice this, and clang-tidy asking why the
    // method was not static is what prompted writing it. Destroying another
    // scene's object through this one is a real mistake with a confusing
    // symptom: the object does go away, and the count that did not move is on
    // the scene the caller was looking at.
    if (Storage::spawned_in(object) != Ref<Scene>(*this)) {
        RMP_REPORT_ONCE("SCENE: destroy() was given an object that belongs to "
                        "another scene. Destroying it anyway; call object.destroy().");
    }
    object.destroy();
}

int Scene::object_count() const {
    const std::vector<unsigned> *indices = indices_for(this);
    if (indices == nullptr) return 0;
    int n = 0;
    for (const unsigned index : *indices) {
        Cell *slot = slot_at(index);
        if (slot != nullptr && slot->occupied && slot->object != nullptr &&
            slot->object->alive()) {
            ++n;
        }
    }
    return n;
}

// ---------------------------------------------------------------------------
// The frame
// ---------------------------------------------------------------------------

namespace objects::detail {

// The anonymous-namespace one, reachable from the camera. Qualified, so it
// finds the file-scope function and not this wrapper.
Rectangle view_rect() { return rmp::view_rect(); }

void set_test_screen(const float width, const float height) {
    // Anything that is not a size -- zero, negative, NaN, infinite -- is
    // "no test screen": the window again.
    const bool size =
        width > 0 && height > 0 && std::isfinite(width) && std::isfinite(height);
    test_screen.width = size ? width : 0;
    test_screen.height = size ? height : 0;
}

void mark_for_release(unsigned index) {
    pool.pending_free.push_back(index);
    bump_world_version();
}

unsigned world_version() { return pool.world_version; }

void bump_world_version() {
    ++pool.world_version;
    pool.magnets.clear();
}

namespace {

// Returns whether the object was TELEPORTED -- moved somewhere it did not
// travel to. Only WRAP does that; CLAMP and BOUNCE shift it by the depth it had
// gone past the wall, which is a correction and not a jump. The caller uses it
// to re-mark the position, because the swept test reads the difference between
// where the object was and where it is, and a wrap is the width of the world.
bool apply_edges(Object &object) {
    if (object.edges == Edge::NONE) return false;

    // Empty bounds mean the MAP when the scene has one and the camera's VIEW
    // when it does not. That is the difference between a paddle in a
    // one-screen game, which wants the window, and a player in a Tiled level,
    // which wants the level -- and neither of them should have to say so. The
    // view and not the window, because a camera that has moved to x = 5000
    // makes "the window" a rectangle nothing on screen is inside.
    Rectangle area = object.bounds;
    const Ref<Scene> scene = Storage::spawned_in(object);
    if (empty_rect(area) && scene && scene->map.valid()) area = scene->map.bounds();
    if (empty_rect(area)) area = scene ? scene->camera.view() : view_rect();
    const Rectangle box = object.world_bounds();
    // An object somewhere no float can say is nowhere, and has no edge to
    // reach -- at infinity, CLAMP's correction was inf - inf. And an area no
    // float can say is a mistake in the game: its edges are not where it
    // meant them, and a correction towards one is a jump to infinity.
    if (!finite_box(box)) return false;
    if (!finite_box(area)) {
        RMP_REPORT_ONCE("OBJECT: an edge rule's bounds (%g, %g, %g, %g) are not a box a "
                        "float can say; the rule does nothing.",
                        static_cast<double>(area.x), static_cast<double>(area.y),
                        static_cast<double>(area.width),
                        static_cast<double>(area.height));
        return false;
    }
    // Every correction below is a difference of two finite numbers, which can
    // still be past FLT_MAX: a box at -3e38 clamped into bounds at 3e38. Such
    // a correction is not made.
    const Vector2 was = object.position;
    const Vector2 was_moving = object.velocity;

    const float left = area.x;
    const float right = area.x + area.width;
    const float top = area.y;
    const float bottom = area.y + area.height;

    switch (object.edges) {
        case Edge::CLAMP: {
            if (box.x < left) object.position.x += left - box.x;
            if (box.x + box.width > right)
                object.position.x -= (box.x + box.width) - right;
            if (box.y < top) object.position.y += top - box.y;
            if (box.y + box.height > bottom)
                object.position.y -= (box.y + box.height) - bottom;
            break;
        }
        case Edge::BOUNCE: {
            // The velocity is only flipped when it points OUT of the world. An
            // object that starts overlapping the wall would otherwise flip
            // every frame and vibrate against it instead of leaving.
            if (box.x < left) {
                object.position.x += left - box.x;
                if (object.velocity.x < 0) object.velocity.x = -object.velocity.x;
            }
            if (box.x + box.width > right) {
                object.position.x -= (box.x + box.width) - right;
                if (object.velocity.x > 0) object.velocity.x = -object.velocity.x;
            }
            if (box.y < top) {
                object.position.y += top - box.y;
                if (object.velocity.y < 0) object.velocity.y = -object.velocity.y;
            }
            if (box.y + box.height > bottom) {
                object.position.y -= (box.y + box.height) - bottom;
                if (object.velocity.y > 0) object.velocity.y = -object.velocity.y;
            }
            break;
        }
        case Edge::WRAP: {
            bool wrapped = false;
            // Completely past a side, not merely touching it: an asteroid that
            // teleported the instant it grazed the edge would pop rather than
            // slide across.
            //
            // And it comes back JUST OUTSIDE the far edge, so it slides in the
            // way it slid out. Shifting by the width of the world instead put
            // it back INSIDE -- an object that left the left edge reappeared
            // some way in from the right, which reads as a jump. The test for
            // both axes is what said so.
            if (box.x + box.width < left) {
                object.position.x += right - box.x;
                wrapped = true;
            } else if (box.x > right) {
                object.position.x += left - (box.x + box.width);
                wrapped = true;
            }
            if (box.y + box.height < top) {
                object.position.y += bottom - box.y;
                wrapped = true;
            } else if (box.y > bottom) {
                object.position.y += top - (box.y + box.height);
                wrapped = true;
            }
            if (!finite(object.position)) {
                object.position = was;
                return false;
            }
            return wrapped;
        }
        case Edge::DESTROY: {
            // Completely outside, again for a concrete reason: a bullet fired
            // from a muzzle on the edge of the screen would die at birth if
            // touching the boundary were enough. And only after it has been
            // INSIDE once: a runner spawns its obstacles ahead of the camera,
            // outside the view, and every one of them used to die on its first
            // frame -- DESTROY means "it left", and nothing can leave a place
            // it has not been.
            const bool out = box.x + box.width < left || box.x > right ||
                box.y + box.height < top || box.y > bottom;
            // Where it was before this frame's integration counts as well: a
            // bullet spawned inside and fast enough to be outside by the time
            // the edges are checked has still been inside.
            const Vector2 before = Storage::previous_position(object);
            const float dx = before.x - object.position.x;
            const float dy = before.y - object.position.y;
            const bool was_out = box.x + dx + box.width < left || box.x + dx > right ||
                box.y + dy + box.height < top || box.y + dy > bottom;
            if (!out || !was_out) Storage::set_entered_bounds(object, true);
            if (out && Storage::entered_bounds(object)) object.destroy();
            break;
        }
        case Edge::NONE:
        default:
            break;
    }
    if (!finite(object.position)) {
        object.position = was;
        object.velocity = was_moving;
    }
    return false;
}

// ---- THE MAP IS SOLID -------------------------------------------------------
//
// A solid object that moves is stopped by the map's solid cells. Not in the
// collision pass with the objects, and the reason is the classic one: pushing
// a box out of each overlapping cell along its shortest way out makes a player
// running along a floor of tiles catch on the seam between two of them, where
// the shortest way out of the next tile is sideways. So here, during the
// move, EACH AXIS ON ITS OWN, x and then y: running is tested only against
// walls and falling only against floors, and a seam is never a wall.
//
// Fast objects move in steps no longer than half the smallest cell or half
// the object, so a fall faster than a tile per frame lands on the floor
// instead of passing through it. The step that would end inside a solid cell
// is bisected down to the contact, and the velocity along that axis becomes
// zero: the landing, or the head on the ceiling.

constexpr int CONTACT_BISECTIONS = 12; // half a cell / 4096: well under a pixel
// The most steps one axis takes in one frame. Half a cell each, so this is
// tens of thousands of pixels per frame before an absurd velocity starts
// stepping over cells -- and the frame never turns into a million solid_in()
// calls, nor casts a step count past INT_MAX.
constexpr float MAX_STEPS = 4096;

bool in_map(const Tilemap &map, const Object &object) {
    return map.solid_in(object.world_collider());
}

// An object that is ALREADY inside a solid cell -- spawned in a wall, or
// pushed into the floor by another object in the collision pass -- is moved
// out the shortest way among the four, up to a cell plus its own size. Left
// there, every axis would be blocked from its first step and it would be
// stuck for good. Up wins a tie, which is the right answer for the commonest
// case: something pushed into the floor.
void push_out(Object &object, const Tilemap &map, float cell) {
    const Rectangle box = object.world_collider();
    const float reach = cell + std::max(box.width, box.height);
    const std::array<Vector2, 4> directions{
        { { 0, -1 }, { -1, 0 }, { 1, 0 }, { 0, 1 } }
    };
    float best = 0;
    Vector2 best_direction{};
    const Vector2 start = object.position;
    for (const Vector2 &d : directions) {
        // Out along d, in steps of a pixel, then bisected back to the edge.
        float out = 0;
        const int pixels = static_cast<int>(std::min(reach, 4096.0f));
        for (int px = 1; px <= pixels; ++px) {
            const auto step = static_cast<float>(px);
            object.position = Vector2{ start.x + (d.x * step), start.y + (d.y * step) };
            if (!in_map(map, object)) {
                out = step;
                break;
            }
        }
        if (out == 0) continue;
        float lo = out - 1;
        float hi = out;
        for (int i = 0; i < CONTACT_BISECTIONS; ++i) {
            const float mid = (lo + hi) / 2;
            object.position = Vector2{ start.x + d.x * mid, start.y + d.y * mid };
            if (in_map(map, object))
                lo = mid;
            else
                hi = mid;
        }
        if (best == 0 || hi < best) {
            best = hi;
            best_direction = d;
        }
    }
    object.position = start;
    if (best > 0) {
        object.position = Vector2{ start.x + best_direction.x * best,
                                   start.y + best_direction.y * best };
    }
}

void move_through_map(Object &object, const Tilemap &map, Vector2 step) {
    const float cell = tilemap::detail::smallest_cell(tilemap::detail::Access::data(map));
    const Rectangle box = object.world_collider();
    if (cell <= 0 || box.width <= 0 || box.height <= 0) {
        object.position.x += step.x;
        object.position.y += step.y;
        return;
    }
    if (in_map(map, object)) push_out(object, map, cell);
    if (in_map(map, object)) {
        // BURIED: no way out within a cell plus its own size, in any of the
        // four directions. It stays where it is and stops. Letting it move
        // freely instead was letting gravity take it down through every solid
        // row of the map -- and a body visibly stuck in a wall is a level bug
        // somebody can see, where one that fell out of the world is a mystery.
        object.velocity = Vector2{};
        return;
    }
    const float limit = std::max(1.0f, std::min({ cell, box.width, box.height }) / 2);

    for (int axis = 0; axis < 2; ++axis) {
        const float travel = axis == 0 ? step.x : step.y;
        if (travel == 0 || !std::isfinite(travel)) continue;
        float &coordinate = axis == 0 ? object.position.x : object.position.y;
        const float wanted = std::ceil(std::fabs(travel) / limit);
        const int steps = static_cast<int>(std::min(wanted, MAX_STEPS));
        const float increment = travel / static_cast<float>(steps);
        for (int i = 0; i < steps; ++i) {
            const float from = coordinate;
            coordinate = from + increment;
            if (!in_map(map, object)) continue;
            // This increment ends inside: find the contact within it.
            float lo = 0;
            float hi = 1;
            for (int k = 0; k < CONTACT_BISECTIONS; ++k) {
                const float mid = (lo + hi) / 2;
                coordinate = from + (increment * mid);
                // `coordinate` is a reference into object.position: every step moves
                // what in_map() reads, and cppcheck does not follow the alias.
                // cppcheck-suppress knownConditionTrueFalse ; it changes with coordinate
                if (in_map(map, object))
                    hi = mid;
                else
                    lo = mid;
            }
            coordinate = from + (increment * lo);
            float &speed = axis == 0 ? object.velocity.x : object.velocity.y;
            speed = 0;
            break;
        }
    }
}

// collision_layer is directly writable. Reuse candidates only across consecutive
// plain pickups with no game code between them. Any new callback on that path
// must end the run BEFORE entering the callback. Reports can call a game sink,
// so nearest_offset also verifies the report count before reading a group.
bool plain_magnet([[maybe_unused]] const Object &object) {
#ifdef __cpp_rtti
    return typeid(object) == typeid(Object) && object.edges == Edge::NONE &&
        !object.solid && only_magnet(object);
#else
    return false;
#endif
}

struct MagnetScope {
    MagnetScope() = default;
    MagnetScope(const MagnetScope &) = delete;
    MagnetScope &operator=(const MagnetScope &) = delete;
    MagnetScope(MagnetScope &&) = delete;
    MagnetScope &operator=(MagnetScope &&) = delete;
    ~MagnetScope() {
        pool.magnets.clear();
        pool.magnets.requested = false;
    }
};

} // namespace

void update(const Scene &scene, float delta) {
    const std::vector<unsigned> *start = indices_for(&scene);
    if (start == nullptr) return;

    // Everything in this pass is about to move, so whatever the collision grid
    // was built from is out of date before the first object runs.
    bump_world_version();

    const MagnetScope scope;
    // A snapshot of the size, so an object spawned during this pass gets its
    // _ready() now and its first _update() next frame.
    const std::size_t count = start->size();
    for (std::size_t i = 0; i < count; ++i) {
        // Looked up again every iteration, and this is not caution for its own
        // sake: _update() is the user's code, it may spawn, and a spawn can
        // grow BOTH vectors underneath -- the list of scenes and the list of
        // indices. A reference taken before the loop is a dangling one by the
        // time the loop uses it.
        const std::vector<unsigned> *indices = indices_for(&scene);
        if (indices == nullptr || i >= indices->size()) break;
        const unsigned index = (*indices)[i];

        const Cell *slot = slot_at(index);
        if (slot == nullptr || !slot->occupied || slot->object == nullptr) continue;
        Object *object = slot->object.get();
        if (!object->alive()) continue;

        // Behaviors first, then the object's own _update: the framework's
        // code runs and then yours, so yours has the last word on what the
        // frame leaves behind.
        MagnetRun &run = pool.magnets;
        if (run.requested) {
            if (plain_magnet(*object)) {
                run.current = Ref<const Object>(*object);
            } else {
                run.clear();
            }
        }
        update_behaviors(*object, delta);
        run.current = {};
        if (!object->alive()) continue;

        object->_update(delta);
        if (!object->alive()) continue; // it may have destroyed itself

        // AFTER _update and before the integration, which is the only place it
        // can go. The user's code is entitled to teleport an object by writing
        // position, and a teleport is not a sweep -- a game that moves
        // something across the map must not collide with everything on the line
        // between. Marking before _update swept the teleport too, and the test
        // named "a teleport is not a sweep" is what said so.
        Storage::remember_position(*object);

        // A frame with no time in it is not integrated AT ALL, and the reason
        // is the accumulator rather than the arithmetic: multiplying by zero
        // changes nothing, but TAKING the force empties it, so a push applied
        // before the first frame is silently spent on a frame that could not
        // use it. The frame time raylib reports is 0 on frame one, which is
        // exactly where an apply_force from _ready lands -- and that is why
        // Pong's and Breakout's ball each sat still. A negative delta is the same
        // refusal for the same money: running the integrator backwards is never
        // what a caller meant.
        if (delta > 0) {
            // Gravity and apply_force land in the same accumulator, so an
            // object with gravity_scale = 1 that you push upwards does what it
            // would do in the world. There is no separate path for gravity.
            const float m = object->mass > 0 ? object->mass : 1.0f;
            const Vector2 force = Storage::take_force(*object);
            Vector2 acceleration{ force.x / m, force.y / m };
            acceleration.x += scene.gravity.x * object->gravity_scale;
            acceleration.y += scene.gravity.y * object->gravity_scale;

            const Vector2 moving{ object->velocity.x + acceleration.x * delta,
                                  object->velocity.y + acceleration.y * delta };
            const Vector2 step{ moving.x * delta, moving.y * delta };
            const Vector2 to{ object->position.x + step.x, object->position.y + step.y };
            if (!finite(moving) || !finite(to)) {
                // A speed, a gravity or a mass that carries it past what a float
                // holds -- or a NaN in any of them. It stops where it is: a NaN
                // velocity kept is a NaN position next frame, and that spreads
                // to whatever it touches.
                refuse_motion("a frame's velocity", moving);
                object->velocity = Vector2{};
            } else {
                object->velocity = moving;
                // Solid and free to move: the map stops it (see
                // move_through_map). Anything else -- a coin, a trigger, a
                // bullet, a platform the game moves by hand -- goes where its
                // velocity says.
                if (object->solid && !object->immovable && scene.map.valid()) {
                    move_through_map(*object, scene.map, step);
                } else {
                    object->position = to;
                }
            }
        }

        // A wrap moves the object by the width of the world, and the swept test
        // reads the distance travelled: without re-marking, an asteroid coming
        // back on the far side is tested against the SEGMENT across the whole
        // level and collides with everything on it. Same argument as the
        // teleport above, one step later in the frame.
        if (apply_edges(*object)) Storage::remember_position(*object);
        if (!object->alive()) continue; // Edge::DESTROY

        // The animation clock, once, after the movement. Here and not in the
        // draw pass, because a scene that is updated but not drawn -- one
        // underneath a pause menu with updates_below on -- still has time
        // passing in it, and an animation that froze there would jump when the
        // menu closed.
        rmp::animation::detail::advance(object->sprite, delta);

        // After everything that moves it: this is where a behavior that
        // corrects the final position gets to run. See _late_update in
        // include/rmp/object.h for why it has to be here and not above.
        late_update_behaviors(*object, delta);
    }
}

namespace {

std::span<const unsigned> scene_indices(const Scene &scene) {
    const std::vector<unsigned> *indices = indices_for(&scene);
    if (indices == nullptr) return {};
    return *indices;
}

// Only for internal readers that cannot spawn or destroy objects during the walk.
template <class Visit> void visit_live(std::span<const unsigned> indices, Visit visit) {
#if defined(RMP_TEST_SCENE_WALKS)
    ++pool.scene_walks;
#endif
    for (const unsigned index : indices) {
        Cell *slot = slot_at(index);
        if (slot == nullptr || !slot->occupied || slot->object == nullptr) continue;
        if (slot->object->alive()) visit(*slot->object);
    }
}

} // namespace

#if defined(RMP_TEST_SCENE_WALKS)
std::size_t scene_walks_for_tests() { return pool.scene_walks; }
#endif

std::optional<Vector2> nearest_offset(const Scene &scene, const Object &self,
                                      unsigned layers, float reach) {
    if (layers == 0) return {};
    std::optional<Vector2> result;
    float best = reach;
    const auto consider = [&](const Object &other) {
        if (&other == &self) return;
        const Vector2 offset{ other.position.x - self.position.x,
                              other.position.y - self.position.y };
        const float distance = std::sqrt(offset.x * offset.x + offset.y * offset.y);
        if (distance <= best) {
            best = distance;
            result = offset;
        }
    };

    MagnetRun &run = pool.magnets;
    run.requested = true;
    Ref<Collectors> fill;
    if (run.can_reuse(self)) {
        std::size_t i = 0;
        while (i < run.used && run.groups[i].mask != layers) ++i;
        if (i < run.used) {
            const Collectors &group = run.groups[i];
            if (group.count <= group.members.size()) {
                for (std::size_t j = 0; j < group.count; ++j) {
                    consider(*group.members[j]);
                }
                return result;
            }
        } else if (run.used < run.groups.size()) {
            Collectors &group = run.groups[run.used];
            ++run.used;
            group.mask = layers;
            group.count = 0;
            fill = Ref<Collectors>(group);
        }
    }

    // Keep the common fallback loop free of bookkeeping for dense groups.
    if (!fill) {
        visit_live(scene_indices(scene), [&](const Object &other) {
            if ((other.collision_layer & layers) != 0) consider(other);
        });
        return result;
    }

    visit_live(scene_indices(scene), [&](const Object &other) {
        if ((other.collision_layer & layers) == 0) return;
        if (fill) {
            if (fill->count < fill->members.size()) {
                fill->members[fill->count] = Ref<const Object>(other);
                ++fill->count;
            } else {
                ++fill->count; // Mark this mask as too dense for this run.
                fill = {};
            }
        }
        consider(other);
    });
    return result;
}

std::vector<Object *> live_objects(const Scene &scene) {
    // By value and not through the shared scratch, because a raycast can be
    // issued from inside a _collision that is itself walking one of these, and
    // the inner call would otherwise pull the list out from under the outer.
    std::vector<Object *> out;
    const auto indices = scene_indices(scene);
    out.reserve(indices.size());
    visit_live(indices, [&](Object &object) { out.push_back(&object); });
    return out;
}

const std::vector<Object *> &draw_order(const Scene &scene) {
    pool.draw_order.clear();
    const std::vector<unsigned> *indices = indices_for(&scene);
    if (indices == nullptr) return pool.draw_order;

    for (const unsigned index : *indices) {
        const Cell *slot = slot_at(index);
        if (slot == nullptr || !slot->occupied || slot->object == nullptr) continue;
        // draw_order is a list of Object *, which push_back cannot make from a
        // pointer to const; misc-const-correctness does not follow it there.
        // NOLINTNEXTLINE(misc-const-correctness)
        Object *object = slot->object.get();
        if (object->alive() && object->visible) pool.draw_order.push_back(object);
    }

    // Stable, so that objects on the same layer keep creation order. That is
    // the documented tie-break and it is the one that makes a scene look the
    // same twice.
    std::ranges::stable_sort(pool.draw_order, [](const Object *a, const Object *b) {
        return a->layer < b->layer;
    });
    return pool.draw_order;
}

void draw(const Scene &scene) {
    // A copy, because _draw() is the user's code and may spawn or destroy,
    // and either one writes to the scratch vector underneath.
    const std::vector<Object *> order = draw_order(scene);
    for (Object *object : order) {
        if (!object->alive()) continue; // an earlier _draw() may have killed it
        draw_one(*object);
        draw_behaviors(*object);
        object->_draw();
    }
}

// The rectangle the sprite is showing right now: the sheet's current frame when
// there is a sheet, the explicit `source` when there is one, and the whole
// texture otherwise. One place, because the draw pass and world_bounds have to
// agree or the picture and the collider drift apart.
Rectangle sprite_source(const Sprite &sprite) {
    if (sprite.sheet.valid()) {
        const SheetData &data = sprite.sheet.raw();
        if (data.frame_count() > 0) {
            const int index = sprite.ours.frame < 0
                ? 0
                : (sprite.ours.frame >= data.frame_count() ? data.frame_count() - 1
                                                           : sprite.ours.frame);
            return data.frame(index).source;
        }
    }
    if (sprite.source.width > 0 && sprite.source.height > 0) return sprite.source;
    if (sprite.texture.valid()) {
        const Texture2D &tex = sprite.texture;
        return Rectangle{ 0, 0, static_cast<float>(tex.width),
                          static_cast<float>(tex.height) };
    }
    return Rectangle{};
}

void draw_one(const Object &object) {
    if (object.sprite.sheet.valid()) {
        const SheetData &data = object.sprite.sheet.raw();
        Rectangle source = sprite_source(object.sprite);
        if (object.flip_x) source.width = -source.width;
        if (object.flip_y) source.height = -source.height;

        float w = object.sprite.size.x > 0 ? object.sprite.size.x
                                           : static_cast<float>(data.width);
        float h = object.sprite.size.y > 0 ? object.sprite.size.y
                                           : static_cast<float>(data.height);
        w *= object.scale.x;
        h *= object.scale.y;
        const Rectangle dest{ object.position.x, object.position.y, w, h };
        const Vector2 origin{ object.sprite.origin.x * w, object.sprite.origin.y * h };
        DrawTexturePro(data.texture, source, dest, origin, object.rotation,
                       object.sprite.tint);
        return;
    }
    if (object.sprite.texture.valid()) {
        const Texture2D &tex = object.sprite.texture;
        Rectangle source = object.sprite.source;
        if (source.width <= 0 || source.height <= 0) {
            source = Rectangle{ 0, 0, static_cast<float>(tex.width),
                                static_cast<float>(tex.height) };
        }
        // Flipping is a negative source rectangle, which is raylib's own
        // convention and costs nothing.
        if (object.flip_x) source.width = -source.width;
        if (object.flip_y) source.height = -source.height;

        float w = object.sprite.size.x;
        float h = object.sprite.size.y;
        if (w <= 0 || h <= 0) {
            w = source.width < 0 ? -source.width : source.width;
            h = source.height < 0 ? -source.height : source.height;
        }
        w *= object.scale.x;
        h *= object.scale.y;

        const Rectangle dest{ object.position.x, object.position.y, w, h };
        const Vector2 origin{ object.sprite.origin.x * w, object.sprite.origin.y * h };
        DrawTexturePro(tex, source, dest, origin, object.rotation, object.sprite.tint);
        return;
    }

    switch (object.shape.kind) {
        case ShapeKind::RECTANGLE: {
            const float w = object.shape.size.x * object.scale.x;
            const float h = object.shape.size.y * object.scale.y;
            const Rectangle dest{ object.position.x + object.shape.offset.x,
                                  object.position.y + object.shape.offset.y, w, h };
            // The origin is half the size because position is the centre.
            const Vector2 origin{ w / 2, h / 2 };
            if (object.shape.filled) {
                DrawRectanglePro(dest, origin, object.rotation, object.shape.color);
            } else {
                DrawRectangleLinesEx(
                    Rectangle{ dest.x - origin.x, dest.y - origin.y, w, h },
                    object.shape.thickness, object.shape.color);
            }
            break;
        }
        case ShapeKind::CIRCLE: {
            const Vector2 centre{ object.position.x + object.shape.offset.x,
                                  object.position.y + object.shape.offset.y };
            // The same one axis world_bounds() and the collider use.
            const float r = object.shape.radius * circle_scale(object.scale);
            if (object.shape.filled) {
                DrawCircleV(centre, r, object.shape.color);
            } else {
                DrawCircleLinesV(centre, r, object.shape.color);
            }
            break;
        }
        case ShapeKind::NONE:
        default:
            break;
    }
}

void begin_spawn_budget(Scene &scene, int left) {
    spawning.budgets.push_back({ Ref<Scene>(scene), left });
}

void end_spawn_budget() {
    if (!spawning.budgets.empty()) spawning.budgets.pop_back();
}

void collect() {
    // The inert ones go with the frame they were handed out in.
    spawning.inert.clear();
    if (pool.pending_free.empty()) return;
    for (const unsigned index : pool.pending_free) {
        Cell *slot = slot_at(index);
        if (slot == nullptr || !slot->occupied) continue;
        // The generation goes up HERE and not on reuse, so that a handle taken
        // out before the object died stops matching the moment the slot is
        // free -- with or without anything ever taking the slot again. Zero is
        // skipped for the same reason it is on spawn, and here it is worse: 0
        // plus the next spawn's 1 is the generation the slot's FIRST object
        // had, so a handle nobody has touched since then comes back to life
        // pointing at somebody else.
        slot->generation += 1;
        if (slot->generation == 0) slot->generation = 1;
        slot->occupied = false;
        slot->object.reset();
        pool.free_slots.push_back(index);
    }
    pool.pending_free.clear();

    // Take the freed indices out of their scene's list. Done once per frame
    // rather than per destruction, because a wave of bullets dying together is
    // the normal case and one pass is cheaper than fifty erases.
    for (SceneObjects &entry : pool.by_scene) {
        const auto gone = std::ranges::remove_if(entry.indices, [](unsigned index) {
            const Cell *slot = slot_at(index);
            return slot == nullptr || !slot->occupied;
        });
        entry.indices.erase(gone.begin(), gone.end());
    }
    bump_world_version();
}

void release_scene(Scene &scene) {
    const std::vector<unsigned> *found = indices_for(&scene);
    if (found == nullptr) return;
    // A copy, because _end() is entitled to touch other objects and anything
    // it does can reach back into this list.
    const std::vector<unsigned> indices = *found;
    for (const unsigned index : indices) {
        Cell *slot = slot_at(index);
        if (slot == nullptr || !slot->occupied || slot->object == nullptr) continue;
        if (slot->object->alive()) slot->object->destroy();
    }
    collect();
    const auto gone =
        std::ranges::remove_if(pool.by_scene, [&scene](const SceneObjects &entry) {
            return entry.scene == &scene;
        });
    pool.by_scene.erase(gone.begin(), gone.end());
    bump_world_version();
}

void reset_for_tests() {
    set_test_screen(0, 0);
    spawning.inert.clear();
    spawning.budgets.clear();
    pool.by_scene.clear();
    pool.pending_free.clear();
    pool.draw_order.clear();
    pool.free_slots.clear();
    pool.slots.clear();
    bump_world_version();
}

int live_count() {
    int n = 0;
    for (const Cell &slot : pool.slots) {
        if (slot.occupied && slot.object != nullptr && slot.object->alive()) ++n;
    }
    return n;
}

int slot_count() { return static_cast<int>(pool.slots.size()); }

void set_generation_for_tests(unsigned index, unsigned generation) {
    Cell *slot = slot_at(index);
    if (slot == nullptr) return;
    slot->generation = generation;
}

} // namespace objects::detail

} // namespace rmp
