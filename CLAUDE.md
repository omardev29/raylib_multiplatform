# CLAUDE.md

Read this first. It is the map of the project and the short list of things that
have already cost time once.

## Where you are

This is the framework's own repository, `rmp`. It is usually
checked out inside `project_raylib/`, the repository of plans and docs, whose
CLAUDE.md imports this one and adds the map of the repositories beside it --
among them `../next_architecture/` (where the framework is going, and the
authority on it), `../PROGRESS.md` (the live state of execution: **start every
cold session there**) and `../rmp-docs/` (the documentation site).

## How an agent works here

Many agents work on this repository at once -- in the cloud, at any hour -- and
`main` changes only by pull request.

- **One task, one branch, one worktree.** A branch off the current
  `origin/main`, named for the task, in a working tree no other session uses
  (`git worktree add`; "One session per working tree" below says why). The
  branch's diff is that task and nothing else.
- **Issues labelled `nightly-finding` come first.** `deep.yml` opens one per
  signature with the command that replays it (`tools/finding.py`). Replay it,
  make it a named case that is red before the fix (the `rmp-verify` skill says
  where each kind goes), and close it from the pull request: `Fixes #N`.
- **The ladder before the pull request, and the pull request says what it
  showed.** `rmp fmt check`, `rmp lint` and `rmp test`, always; `rmp test
  examples` when the public API, an example, a scene, the input or the UI
  changed; `rmp test sanitize` when something parses, casts or frees; `rmp test
  fuzz` when a parser changed; `rmp test coverage` in the pinned image when
  `src/rmp` changed. `.github/pull_request_template.md` asks for each stage and
  where it ran -- the laptop or the pinned image -- what was seen red first, and
  what is not verified. A pull request is ready when its required checks are
  green, not before.
- **What needs Omar, and nobody else** (narrowed by Omar, 2026-10-13, to what
  only he may approve; `../next_architecture/08-plan.md` §1.4 says how it falls
  on the plan's cards):
  - **An API change**: any change to a public header under `include/`, a
    comment included, or to a key of the `.toml` -- a key or a default of
    `DEFAULTS` in `tools/configure.py`, a key of `rmp.toml`.
    The `api` job (`tools/api_change.py`) labels the pull request `api-change`
    and fails until it also carries `api-approved`, which only Omar adds -- it
    reads who added it. An agent never adds or removes `api-approved`; the pull
    request says why the API has to change. A header that
    `../next_architecture/` designs word for word is a design he already
    approved: it still carries `api-approved`, and his review is whether it
    matches the section that designs it.
  - **A decision this file calls his** -- "Omar, <date>", "by Omar's
    decision". Changing one, or working around one, is his call.
  - **A rule or a gate loosened, or one nobody specified**
    (`rules-approved`): this file, `.claude/` (the skills),
    `../next_architecture/`, `.clang-tidy`, `.clang-format`, every
    `tools/*_check.*` and `tools/lint*`, every list that only shrinks, and every
    test that enforces a rule rather than a behaviour -- whenever the change
    loosens or removes one, or adds or words one that no card of the plan
    specifies. See "Rules are Omar's" below.
  - **What a target ships** (`target-approved`): a target added or removed;
    what is packaged, published or how (`_release.yml`, `_itch.yml`, the
    packaging steps); the release flags; a new dependency under `thirdparty/`,
    a vendored library's version in `thirdparty/FROZEN_VERSIONS.md`, and its
    licence row; the glibc floor of a Linux binary; a line of
    `tools/size_budget.txt` not measured in the pinned image (Windows, macOS,
    the BSDs).
  - **A change a player can see** (`behaviour-approved`): an existing e2e
    golden that moves, a project's under `projects/` too; the render hash; a
    default of the framework.
  - **An architectural decision the plan has not made**, of any size: a new
    module or header, a new layer, a change to how two parts talk, a new kind
    of file the project keeps. When in doubt, it is one. What
    `../next_architecture/` designs is decided; a design found wrong goes back
    to him, through a pull request to the metarepo.
  - **A release tag.** Only Omar tags a release.
  - **Secrets and GitHub's settings**: secrets, tokens, repository variables,
    branch protection, rulesets, labels, Pages, a workflow's `permissions:`.

  Say what is needed in the pull request, and stop there. The labels above are
  Omar's alone, like `api-approved`. An agent never adds or removes one. Until
  the job that checks them exists (task H7 of `../next_architecture/08-plan.md`),
  the pull request names the label it needs in its first line and waits.
- **What does not wait for him** (Omar, 2026-10-13): everything else merges
  when its required checks are green and **an agent that did not write it has
  reviewed it**. That includes what used to wait for a label:
  - a pull request of more than 40 files;
  - the goldens of a **new** example, game or template, recorded in the pinned
    image, every picture looked at by the author and by the reviewer and
    described in the pull request;
  - a gate, a rule or a test that enforces a rule, added as a card of the plan
    specifies it, and a change to this file or a skill that a card names and
    words;
  - a line of `tools/size_budget.txt` measured in the pinned image, with its
    delta and its reason in the pull request. A 2D line that grows because of
    3D is not a measurement: it breaks "A 2D game pays nothing for 3D", below;
  - an image a card of the plan builds, once the image repository's verify
    workflow is green on every architecture it builds, and the pull request
    that pins its digest and the versions of the tools it carries;
  - a list a card asks for in its pull request (the MSVC warnings left, say);
  - generated music, which ships tagged `unreviewed` until Omar has listened;
  - the boot screenshots of the 3D examples and games, looked at by the
    reviewer; Omar looks at them himself before he tags.

  **The review** is a reading by a fresh agent that did not write the change --
  a subagent given only the card, the design sections and the diff, or the
  Claude Code Review app once it is installed -- against the card, the ladder
  and this file, with its findings posted on the pull request. A blocking
  finding is fixed, or answered with why not. A task never reviews its own
  pull request, or turns on its auto-merge. **The merge**: the reviewer turns
  on GitHub's auto-merge once no blocking finding is open (a task that pushes
  after that turns it off first, and the review is read again), and it waits
  for the required checks,
  which include `api` and H7's `approvals`, so a pull request that needs a
  label cannot merge without it. Auto-merge exists only once H7 has merged,
  and never in the metarepo; until then, and there, Omar merges.
- **Never push to `main`**, and never force-push a branch that is not yours.
- **Never weaken a gate to get green.** A floor lowered, a list that only
  shrinks grown (`tools/lint_debt.txt`, `tools/pointer_ratchet.txt`,
  `tools/untested_api.txt`, `tests/property/waivers.txt`,
  `tests/e2e/pending.txt`), a test skipped or deleted, a tolerance on a golden,
  a `NOLINT` or a suppression without its reason, a `continue-on-error`, an `||
  true` after a check: none of it is a fix. A gate that is wrong is fixed in
  the gate, with the test that shows it was wrong -- or the pull request says
  why, and Omar decides.
- **Rules are Omar's.** An agent never adds, changes or removes a rule --
  here, in a skill, in `../next_architecture/`, or in a gate -- without his
  approval (`rules-approved`, above), unless a card of the plan specifies it;
  the plan is his, and that is where he approved it. That includes "small"
  ones: a new ban, a stricter lint, an exception list, a sentence that tells
  the next agent what to avoid. **A bug is fixed in the code that has it,
  never by a rule that bans what the bug touched.** The case this exists for
  came from another project.
  An agent working in C++26 hit a bug with the standard library's modules,
  wrote a rule into its CLAUDE.md that banned every STL module, and rewrote the
  whole codebase to obey it. Nobody had asked, and nobody noticed for a long
  time. A rule is a decision about the whole codebase, so it is Omar's. When a
  rule seems needed, the pull request proposes it, with the evidence, and
  stops.
- **Decisions are written down where they bind.** Every architectural or
  behavioural decision Omar takes goes into this file, with "Omar, <date>", in
  the same pull request that implements it. A decision that lives only in a
  pull request's thread is lost to the next agent.
- **In the cloud, the metarepo is checked out with this repository**
  (Omar, 2026-10-12). On Omar's machine this repository sits inside it, so
  the plan and `DECISIONS.md` are `../next_architecture/`, beside
  `../CLAUDE.md` and `../PROGRESS.md`. The cloud clones the repositories side
  by side (seen 2026-10-13), so there they are
  `../project_raylib/next_architecture/`, `../project_raylib/CLAUDE.md` and
  `../project_raylib/PROGRESS.md`; every `../next_architecture/` in this file
  means that. Read the plan's task card and the design sections it names
  before starting. The pull request's description is still the report. A
  cloud task does not edit `../PROGRESS.md`, and changes
  `../next_architecture/` only through a pull request of its own to the
  metarepo, which needs `rules-approved` unless a card words the change.

## What the project is

A C++20 **framework** (it used to call itself a template) for shipping raylib
games to **17 targets** from one codebase — Windows, Linux, macOS, Web, Android,
iOS and the three BSDs — with CI that builds them, boots them, and checks they
put pixels on the screen.

Everything it adds on top of raylib lives under `rmp::`: `rmp::app`,
`rmp::Scene`/`rmp::Object` with `rmp::behavior`, `rmp::input`, `rmp::ui`,
`rmp::assets`, `rmp::Tilemap`, `rmp::Camera`, `rmp::audio`, `rmp::save` with
`rmp::Value`, `rmp::random`, `rmp::ads`. **There is no
umbrella header**: one header per module under `include/rmp/`, and a game
includes only the ones it uses. One config file, `rmp.toml`,
which generates the CMake, Gradle and Xcode inputs so they cannot drift out of
sync with it. The framework is compiled once into the `rmp` library; the game
and every example link it.

**Its name is rmp** (Omar, 2026-12-08): the repository is `omardev29/rmp`,
renamed from `raylib_multiplatform`, and the config file is `rmp.toml`,
renamed from `raylib_multiplatform.toml`, with nothing that reads the old
name -- a game made before the rename keeps the framework it was made with,
which reads its own. What only runs in the framework's repository is guarded by its name
(`github.repository == 'omardev29/rmp'`: the canary, the deep campaign); what
tells the framework from a game is a file, `tests/configure_test.py`
(`python3 tools/rmp.py --mode`), never the name.

## The rule that outranks the others

**The API has to be as simple as possible for the user.** Complexity is allowed
to exist for advanced cases; it is not allowed to be in the way of the simple
one. The benchmark, and it is not a slogan, is that a main menu is three
functions:

```cpp
rmp::ui::begin();
if (rmp::ui::button("Play")) play();
if (rmp::ui::button("Quit")) quit();
rmp::ui::end();
```

Anything that makes that longer is wrong, whatever else it buys. Three questions
decide whether a feature enters, in this order:

1. Is there a real game that needs it? "Someone might want it" is a no.
2. Can it be composed from what already exists? Then document the pattern in
   `examples/` instead of adding API.
3. Does it complicate the three-function menu? Then redesign it until it does not.

## Naming

Omar's rule, and checked rather than remembered: `readability-identifier-naming`
in `.clang-tidy` over `src/`, `tests/` and `examples/`, `-Wshadow`, and
`tools/naming_check.sh` for what clang-tidy cannot see -- a branch of `#if` for
another platform, member access, macro names, retired names. The reasons are
here so that nobody "fixes" one back.

| What | Spelling | Example |
|---|---|---|
| Types: class, struct, enum, alias, template parameter | `PascalCase` | `rmp::ui::ButtonOptions` |
| Enum members | `CONSTANT_CASE` | `rmp::ui::Align::TOP_LEFT` |
| Constants: every `constexpr`; a `const` at namespace, class or `static` scope | `CONSTANT_CASE` | `MAX_SPAWNED`, `DeviceState::KEYS` |
| Functions, methods, variables, parameters, public fields, namespaces | `snake_case` | `current_theme()`, `min_height` |
| Private and protected data members | `_snake_case` | `_slot`, `_generation` |
| The hooks we call on your type -- these eight, no other method | `_snake_case` | `_ready` `_update` `_late_update` `_draw` `_collision` `_end` `_suspend` `_resume` |
| Functions you hand us | `on_snake_case` | `on_click`, `on_ready` |
| File-scope mutable state in `src/` and `tests/` | a struct per concern, read as `concern.field` | `context.started`, `pointer.down` |
| File-scope mutable state in `examples/` | `snake_case` | `player` (`examples/assets/01_loading`) |
| Our macros, and every value the `.toml` generates | `RMP_CONSTANT_CASE` | `RMP_GAME`, `RMP_WINDOW_WIDTH` |

- **One spelling per kind, and no prefixes.** No `k`, no `g_`, no trailing `_`.
  A type and a value never look alike at the point of use, and raylib's types
  are PascalCase too, so `rmp::Texture` sits next to `Texture2D`. CONSTANT_CASE
  means "known when it compiles": `const float half = width / 2;` inside a
  function is a variable that does not change, and stays snake_case.
- **An underscore never touches a dot or an arrow.** `foo_.x` and `other._x`
  are both wrong, in the framework too. Another object's private field is
  reached through a private method that says what is taken -- `other.slot()`,
  `other.trade(nullptr)`, `object.take_force()`. The one `x._name` is a hook
  call: `a._collision(b)`.
- **A leading underscore on a METHOD means "the framework calls this".** Only
  the eight hooks wear it (clang-tidy lists them), so a private field never
  takes a hook's name: Object's callbacks are `_click_handler`,
  `_drag_handler`, `_collision_handler`. `_name` is legal as a member and
  reserved at global scope -- which is why the entry-point hooks are `on_*`,
  and the scene hook is `_end`, not `_exit` (POSIX).
- **File state is grouped, and the dot is the mark.** `g_` made a global
  visible at every use. Without it, `started` collided with `started()` in 26
  places, `index`, `log` and `free` with a C library that declares them on
  some platforms and not others, and a parameter `scale` would silently have
  hidden the file's `scale`. A struct per concern keeps the mark and cannot
  collide; `-Wshadow` catches a local that hides one (two functions took
  `int pass`, so the group is `this_pass`). In `examples/`, where one variable
  is often the whole story, a plain name reads better, under the same
  `-Wshadow`.
- **A constant's name must not be somebody else's macro.** `PI` and `DEG2RAD`
  (raylib.h), `EPSILON` (raymath.h), `MIN`/`MAX` (BSD `<sys/param.h>`, rlgl.h),
  `CHECK` (doctest), `DEBUG` (raymob's debug build). The preprocessor replaces
  the name on exactly the platforms that define it: green on Linux, red on
  NetBSD twenty minutes later. Name what the number is for -- `NEAR_ZERO`,
  `TOLERANCE`, `SECTION_COUNT` -- and for pi, `std::numbers::pi_v<float>`
  (clang-tidy's `modernize-use-std-numbers` refuses raylib's `PI`).
  `tools/naming_check.sh --macros` prints the set R6 refuses.
- **Macros are `RMP_`, never `__`.** The preprocessor has one namespace, shared
  with raylib, the C library and the game, and `__x` and `_X` belong to the
  implementation. Generated values follow their table: `[window] width` is
  `RMP_WINDOW_WIDTH`, `[project] name` is `RMP_PROJECT_NAME`. A vendored
  library's knobs keep their names in the one file that configures it
  (`CLAY_IMPLEMENTATION` in `clay_impl.cpp`). **A retired name in `#if` is not
  an error, it is 0** -- `#if APP_SAVE_PORTABLE` after the rename would have
  turned portable saves off on Windows and nowhere else -- so
  `naming_check.sh` refuses every one, and every `#ifndef RMP_X` fallback must
  guard a name the generator emits.
- **CMake options keep their names** (`PRODUCTION_BUILD`, `RESOURCES_PATH`,
  `BUILD_TESTS`). They live in CMake's cache and never reach the preprocessor;
  what the C++ sees is `RMP_PRODUCTION_BUILD` and `RMP_RESOURCES_PATH`.
  Renaming an option turns `-DPRODUCTION_BUILD=ON` into a debug build with
  nothing but an "unused variable" warning.
- **A name in a comment is spelled like the code.** A rename renames the
  comments too.

## Standing rules from Omar

- **A 2D game pays nothing for 3D** (Omar, 2026-10-12). A Pong's release
  binary contains not one line of rmp3d, r3d, Jolt, the 3D physics, raylib's
  model loaders or a 3D shader, and weighs what it weighs today: a few hundred
  KB packed. A 3D game may weigh a gigabyte and use every renderer and physics
  engine there is; a 2D game is not charged for the possibility. How it holds:
  - the 3D code lives in libraries of its own, and **the core never names a 3D
    symbol** (`src/rmp` outside the 3D modules refers to nothing in them, not
    through a hook, not through shutdown, not through input);
  - a static archive gives the linker only the objects something references,
    and `-ffunction-sections`, gc-sections and LTO drop what is left unused. So
    a 2D game that includes a 3D header by mistake and never uses it gets
    nothing from it. A header's declarations, inline functions it does not call
    and templates it does not instantiate emit no code;
  - **no static initialiser in 3D code**, since an object with a constructor at
    namespace scope is kept for its constructor's sake;
  - optional 3D parts (r3d, Jolt, the image codecs) are linked only into a game
    whose `.toml` asks for them, through generated code, never by `#if` in the
    core.

  The guards are task H8 of `../next_architecture/08-plan.md`:
  - a symbol test on the release binaries of the demo game and of
    `examples/games/01_pong`, which fails on any 3D symbol;
  - their size-budget lines;
  - a layering check of `librmp.a`'s undefined symbols;
  - a probe that builds a 2D game with every 3D header included and unused,
    and must come out byte for byte the size of the same game without them.

  Until they exist, every pull request that touches 3D says how it kept this.
- **Every target runs 2D and 3D** (Omar, 2026-10-12). rmp3d, the framework's
  own 3D renderer, and the arcade 3D physics run on all of them: desktop, web,
  Android, iOS, DRM, the BSDs, and the universal `.run` down to its software
  binary. There is no 2D-only target. A target that cannot run them is a
  problem to solve, and **changing what a target ships, or dropping a target,
  is Omar's decision** (`target-approved`).
- **Two 3D renderers and two physics engines, one API** (Omar, 2026-10-12).
  - **rmp3d and the arcade physics are ours:** as simple and as light as they
    can be, with the features `../next_architecture/04-3d.md` and the arcade
    physics' design list and **not one more** (`09-arcade-physics.md`, which
    task D2-arcade writes and Omar merges). Adding a feature or a touch of
    realism to either is Omar's decision.
  - **r3d (the renderer) and Jolt (the physics) are for realism**, and only on
    `linux-x64-glibc`, `windows-x64` and `macos`. `configure.py` refuses them
    with any other target enabled.
  - **The API is the same**, and as simple as the 2D one. What only r3d or Jolt
    can do is API too: under the other backend it **fails to compile**, with a
    message naming the `[3d]` key to set. It never does nothing in silence.
  - **An example that needs r3d or Jolt is a project of its own**, with its
    own `.toml`, built from an `rmp new` copy in a job of its own and played
    there by an e2e script, never a target of the framework's tree, whose
    `.toml` stays on rmp3d and arcade. The tests that need r3d or Jolt build
    in a second tree.
- **Example games and templates are data-driven, and their code is the simplest
  there is** (Omar, 2026-10-12). The platformer (`examples/games/07_platformer`)
  is the model: an enemy, a coin, a door or a moving platform is placed,
  linked and tuned in the editor (LDtk for 2D; Blender's custom properties for
  3D), and the code holds the behaviour, never the content.
  - **No hard-coded positions or level parameters** in the games of
    `examples/games/` and in `templates/`: the positions, sizes, speeds,
    lives, waves and paths of the entities come from the editor, and every
    entity type the editor offers has its factory, and every factory a type in
    the editor. Other numbers -- the UI's layout, a colour, an animation's
    timing -- are named constants.
  - **The six 2D games that came before the rule are exempt, by name** (Omar,
    2026-10-12): `01_pong` to `06_tetris` stay as they are. The rule holds the
    platformer and every game and template added after it; the gate's list of
    the exempt only shrinks.
  - **The framework before raylib:** `rmp::input`, `rmp::assets`, sprites,
    `rmp::ui` and `delta`, never the raylib call they wrap.
  - **The code reads like a description of the game:** small files, small
    functions, names that explain, few comments, and a result that looks good.
    The platformer's effects are the bar.

  The first two points get a gate each (task H9); the third is the reviewer's,
  and the templates' code is the first thing a newcomer reads.

- **Hot reload is JSON and textures, asked for explicitly** (Omar,
  2026-10-31). `rmp::assets::load_value()` gives an `rmp::Value` that
  remembers its file, and a texture remembers its file too: `changed()` says,
  `reload()` reads it again in place, and nothing happens behind the game's
  back. Debug builds on the desktop only; everywhere else `changed()` is false.
  `src/rmp/app/watch.cpp` looks at the files at most every 0.25 s (size and time,
  the bytes only when one moved), so `changed()` can be asked every frame. No
  hot reload of code.
- **The framework's themes have a look of their own** (Omar, 2026-10-31):
  `theme_dark()` and `theme_light()` give buttons a hover and press scale and a
  soft shadow, and panels -- an overlay's content too -- a shadow and an
  appearing fade and rise. Never a text shadow by default. `Theme::styles` is
  where it lives; `t.styles.button = {}` takes it away.
- **tcc is the C compiler of a game's Debug build when it is installed**
  (Omar, 2026-10-31): `[dev] c_compiler = "auto"` in what `rmp new` writes, on
  x86-64 Linux, for the C of raylib and its libraries; the C++ keeps the
  platform compiler. The framework keeps `"same"`: its Debug is sanitized,
  and tcc has no sanitizers. The image carries tcc 0.9.28rc built at one commit.
- **Windows is built from Linux too** (Omar, 2026-10-31): `rmp build windows`
  (MinGW-w64) and `rmp build windows clang-cl` (clang-cl, lld-link and
  Microsoft's CRT and SDK, which xwin downloads on the developer's machine
  once they accept Microsoft's licence -- never in the image, never in CI),
  and `rmp run windows` starts the .exe under Wine.
- **A build degrades with a warning, and never dies, where what it makes is
  still the game** (Omar, 2026-12-08), so that a Linux build still completes
  in 2040 on a toolchain nobody tested. A release hardening flag the
  toolchain refuses is left out and a `WARNING` names each one and what the
  binary does not have without it; a toolchain with no link-time
  optimisation (`check_ipo_supported`) builds without LTO and says so, where
  CMP0069 used to stop the configure; outside the image, a UPX that cannot
  be had ships the binary unpacked and says so (a download that is not the
  pinned sha256 is never run; inside the image a missing UPX is still drift,
  and fails); `CMAKE_POLICY_VERSION_MINIMUM` reads the vendored projects'
  old `cmake_minimum_required()` at our floor on CMake 4 and later. What CI
  ships never degrades in silence: `RMP_REQUIRE_PROTOCOLS=1` there makes a
  missing display protocol an error (`ReleaseDegradesTest`,
  `UpxThatCannotBeHadTest`, `LinuxProtocolsTest`). And a degradation is
  written down as well as said: `rmp_degraded()` (`cmake/degraded.cmake`)
  puts one line in the tree's `rmp-degraded.txt`, `upx_pack.sh` one in
  `build/warnings/`, every job that ships a target uploads them, and the
  `warnings` job of `ci.yml` zips them -- the `warnings` artifact, a `.txt`
  per target -- and names each target that degraded on the run's page
  (`tools/build_warnings.py`, `WarningsZipTest`). A compiler's warnings are
  not in it: only what the build left out.
- **A dependency's warnings are not shown, unless they are errors** (Omar,
  2026-12-08). Every target under `thirdparty/raylib` and `thirdparty/raymob`
  compiles with `-w` (`/w`), and CMake runs every link through
  `tools/build_noise.py link` (`RMP_QUIET_DEPENDENCIES`, on by default; the
  BSD VMs, with no Python, link as before): a failed link prints all it said,
  one that worked all but the warnings whose every place is `thirdparty/` or
  outside the tree -- GCC's LTO on stb_image, zig building its libc++ --
  which go to `rmp-hidden-warnings.log` beside the build. A warning or a note
  that names our code anywhere is ours and is shown, and an error is never
  hidden. The Linux, Windows and web jobs keep their build's log and
  `build_noise.py check` fails a dependency's warning that reached it
  (`BuildNoiseTest`).
- **What `rmp.toml` says is what ships, read out of it** (Omar, 2026-12-08).
  Every job that ships a target runs `tools/toml_check.py` on what it ships:
  the backend raylib was built against (each known by the line it logs when
  it starts), a desktop Linux GLFW build's display protocols (the library GLFW
  opens for each), the title in UTF-8, the modules `[raylib]
  disabled_modules` left out, UPX on the copy in the archive; the web's
  backend (Emscripten's GLFW shim), memory and growth out of the `.wasm`;
  the manifest in the `.aab` (aapt2's protocol buffers); the `.app`'s
  Info.plist. A red one is a bug in the step that dropped the setting, never
  in the `.toml`. `TomlCheckTest` holds every mark to the source that writes
  it and every release job to a step.
- **`rmp doctor` says what this machine has and what it lacks** (Omar,
  2026-12-08): what a build needs (Python, git, CMake, Ninja, a C++
  compiler, a Linux desktop's display headers) and what some commands or a
  faster build need (podman or docker, ccache, mold, lld, tcc, emsdk, the
  Android SDK, NDK and JDK, MinGW-w64, clang-cl, Wine, UPX, gh, clangd,
  clang-format, rsync and ssh), green with its version where it is, and where
  it is not, what it is for and this machine's command to install it. It
  installs nothing, and fails only when a build cannot run (`DoctorTest`).
- **`[linux] protocol` names the display protocols a desktop Linux binary
  speaks** (Omar, 2026-12-08), replacing `[linux] wayland`: `["x11"]` by
  default, `["x11", "wayland"]` for both (GLFW picks at startup), `["wayland"]`
  for Wayland alone, which needs no X11 package to build.
  `cmake/linux_protocols.cmake` looks for each one the way GLFW will and
  leaves out, with a warning that says what the binary loses, one this
  machine cannot build; with none left it stops and names the packages. RGFW
  takes `["x11"]` only. `wayland =` in an old `.toml` is refused with the
  sentence that says what to write instead (`RETIRED_KEYS`).
- **A release does not need GitHub** (Omar, 2026-12-08). `[deploy]
  destinations` says where one `rmp deploy VERSION` sends it, all of them in
  one run: `"github"` (the default) pushes the tag and CI builds every target,
  `"local"` makes it here, `"ssh"` makes it here and copies it to the game's
  server; `--local` or `--ssh` is that one alone, for one run; `"gitlab"` is
  refused until it exists. Every destination is checked before anything is
  built, and the tag is made once, after the copy and before the push.
  `[deploy] local_targets` says what is made here: `"machine"` (this
  machine's desktop target), `"windows"` (MinGW from elsewhere), `"web"`,
  `"android"`. The local half makes, of those, every package this machine
  can make -- `rmp package`'s desktop, Windows, web and Android, each only when
  its target is enabled -- into `build/deploy/<tag>/` with a `SHA256SUMS` (signed
  with `ssh-keygen -Y sign` when `RMP_DEPLOY_SIGNING_KEY` is set), says per
  target what it made, what it skipped and why, and tags here without
  pushing; a package that fails tags nothing. `--ssh` does the same and first
  copies the folder to `[deploy.ssh]` (rsync, with `rrsync -wo` on the server,
  or a chrooted sftp account), the sums last. The key is `RMP_DEPLOY_SSH_KEY`
  (the key or its base64, written 0600 to a private folder for the run and
  removed however it ends), `RMP_DEPLOY_SSH_KEY_FILE` or ssh-agent, never
  printed; `host_key` pins the server's fingerprint, and a server that answers
  with another key gets nothing; empty, the server must already be in
  known_hosts -- never trusted on sight (`DeployHereTest`,
  `DeploySshConfigTest`). Wired and tested against stand-ins: no real server
  has received one yet. Moving CI itself off GitHub is under way (the next
  entries); `[ci] gitlab_paid_runners` (false by default) says whether the
  GitLab pipeline builds macos and ios on GitLab's paid macOS runners, and
  until it has Apple jobs, true says it does nothing.
- **CI's logic lives in `tools/ci/`, and a workflow only says where it runs**
  (Omar, 2026-12-09). A job is `rmp ci <job> ...` -- `tools/ci/<job>.sh`, the
  same script GitHub Actions, GitLab CI and a developer run (in the build
  image, for the Linux ones: `tools/dev_shell.sh ./rmp ci linux release
  linux-x64-glibc` is that job, here) -- and the YAML says the runner, the
  image, the secrets, the artifacts and the order, with what is GitHub's or
  GitLab's alone in their own files. `tools/ci/lib.sh` is what a job asks of
  the service it runs on, said for each: a stage of the log (a group, a
  section, a heading), a failure named for its stage outside it, a warning on
  the run's page, the run's summary, an output a later job reads. The Linux
  and BSD jobs are scripts (`linux.sh`, `bsd.sh`, and `bsd_vm.sh`, which runs
  in the VM; `alpine.sh`, which starts musl inside the Alpine run image), and
  so are `ci.yml`'s `config`, `lint` and `rmp_new` (`config.sh`, `lint.sh`,
  `rmp_new.sh`), its `tidy`, `examples`, `e2e`, `coverage`, `deep` and `docs`
  (Omar, 2026-12-10: a script each, of the same name), the web and Android
  jobs (`web.sh build` and `boot`, `android.sh build` and `guard`, the upload
  key from the service's secrets), windows-x64 built with MinGW-w64 and
  started under Wine (`windows.sh mingw`, GitLab's), and a release's assets
  and its itch.io channels (`release.sh assemble`: one line per target, flat,
  SHA256SUMS of what is attached; `itch.sh check` and `push`) -- the action
  that publishes a GitHub release stays in `_release.yml`, GitHub's own --
  and the Windows jobs built on Windows (`windows_native.ps1 x64`, `clang`,
  `rmp` and `arm64`): PowerShell 7, which `rmp ci` starts for a
  `tools/ci/<job>.ps1`, on `tools/ci/lib.ps1` -- lib.sh's words in
  PowerShell, and `ci_with_env` for a stage whose environment (MSVC's, the
  boot's PATH) no later stage may see -- where a part a game skips begins
  `if (-not (is_framework)) { ... return }`, which `game_view()` reads as it
  reads STAGES, as it reads bash's `is_framework || return 0` -- and the
  macOS and iOS jobs (`apple.sh macos` and `ios`), with Xcode chosen for the
  job alone through `DEVELOPER_DIR` (never `xcode-select`, which changes the
  machine), and Ninja and XcodeGen downloaded at their pins into
  `build/ci/tools/` -- and the framework's own workflows: `deep.yml`'s
  nightly and weekly runs (`nightly.sh plan`, `fuzz`, `properties`,
  `hypothesis`, `mutation`, `report`: a run that finds something records it
  and fails), the canary (`canary.sh config` and `upstream`; `future.sh` and
  `future_windows.ps1` for the newest toolchains, `future.sh setup` run with
  bash before the second checkout, since a distribution's bare image has no
  git), `web-backends.yml` (`web.sh backend BACKEND`, which puts `rmp.toml`
  back however it ends) and Firebase (`firebase.sh check`, `run`, `fetch`).
  What stays in YAML is GitHub's alone: the `api` job's judge (the base's
  copy of `tools/api_change.py`, run on the merge GitHub made), the canary's
  triage (`.github/scripts/canary_triage.py`, which reads the jobs' logs
  through GitHub's API and names the stage a script stopped in, from its
  `FAIL in "<stage>"` line), the uploads, the matrices and the order. A job of stages -- `lint.sh` and the framework's six --
  is a function per stage and a `STAGES` list that gives each to `all` or to
  the `framework` alone -- what a game's CI skips -- run by
  `tools/ci/stages.sh`, and `rmp ci lint STAGE` runs one, which is how
  `rmp_new` runs a game's own tests the way its CI does. What a
  workflow's step was held to, its script is held to: shellcheck over
  `tools/` and `tools/ci/` in the lint job, every gate that read the workflows reads the
  scripts they run (`job_code()`, `ci_scripts_called()`, `ci_script_images()`
  in `tests/configure_test.py`; `job_steps()` and `game_view()`, the stages of
  `lint.sh` and what a game reaches of it, in `tests/rmp_test.py`), and a
  test that ran a step runs the script, with stand-ins, in a `CiSandbox`.
- **GitLab runs the same jobs, chosen by the same `.toml`** (Omar,
  2026-12-09). `.gitlab-ci.yml` is the framework's and every game's, the same
  but for the rules `[ci] on_push` writes between its markers
  (`sync_gitlab_rules()`, as `ci.yml`'s triggers): a config job runs
  `configure.py --print-gitlab` in the build image and starts what it prints
  as a child pipeline -- `rmp ci lint` (GitHub's lint job), `rmp ci rmp_new`
  and the framework's `tidy`, `examples`, `e2e`, `coverage`, `deep` and
  `docs` in the framework, `rmp ci linux release <target>` for every
  enabled Linux target on GitLab's hosted runners of its architecture, musl
  started by `tools/ci/alpine.sh` in the Alpine run image as the job's own
  image, `rmp ci web build`, `rmp ci android build` (the upload key in the
  project's masked CI/CD variables, GitHub's secrets' names) and
  windows-x64 built with MinGW-w64 and started under Wine (`rmp ci windows
  mingw`; Omar, 2026-12-10) -- with every image by the digest
  `FROZEN_VERSIONS.md` pins (`versions_check.sh` reads `.gitlab-ci.yml` too),
  and what GitHub uploads kept as artifacts. What GitLab cannot run, or not
  yet, is a job that says so and passes: DRM is built but not started (vkms
  is a kernel module a container cannot load), riscv64 is the cross build,
  the web is built and not booted (Playwright needs Node 20, which no pinned
  image carries), what a Windows release ships is built on Windows, the BSDs
  need KVM GitLab's runners do not have (left for later, Omar, 2026-12-10),
  and Apple's jobs, scripts now (`rmp ci apple`), wait for GitLab's paid
  macOS runners to be wired (`GitlabPipelineTest`).
  Firebase stays GitHub's alone (Omar, 2026-12-10). `"gitlab"` in `[deploy] destinations` stays refused
  until a release can be published from there.
- **A BSD job fails, saying why, on a machine that cannot hold its VM**
  (Omar, 2026-12-09). `rmp ci bsd prepare` asks the runner before the VM
  exists: the VM's 2 cores and 6 GiB and 1 core and 2 GiB beside them, 8 GiB
  free for its disk and builds, and KVM for a VM of the runner's own
  architecture (arm64's is translated whatever the runner has). Started
  anyway, the VM took the runner down with it -- GitHub's smaller runners for a
  private repository died as "The runner has received a shutdown signal" -- or
  ran for hours past the timeout. The size is said there once and the
  workflow reads it from the step's outputs (`BsdJobTest`).
- **`rmp package` makes here what a release ships** (Omar, 2026-10-31):
  desktop, windows, web and android (signed with the developer's upload key,
  from the four `ANDROID_KEY*` variables). The web and Android jobs run it and
  compare it with what they ship.
- **The development container is the build image** (Omar, 2026-10-31):
  `.devcontainer/devcontainer.json` is the pinned image plus a noVNC desktop,
  copied into every game by `rmp new`; `versions_check.sh` holds its digest to
  the workflows'.
- **clangd checks the game's code and trusts the framework's** (Omar,
  2026-11-21). One `.clangd`, copied into every game, reads the desktop debug
  build's database (`build/debug`) on every machine -- no NDK, no Android
  database, no script that rewrites it. In `include/rmp/`, `src/rmp/`,
  `thirdparty/`, `raymob/` and `ios/` it gives completion, hover and
  declarations and reports nothing, runs no clang-tidy and indexes no source;
  the game's files are diagnosed as the compiler would, warnings as warnings.
  `ClangdConfigTest` holds the line between the two. In the game's files the
  include cleaner says nothing about the framework's headers and what they
  carry (`IgnoreHeader`, `include/rmp/` and `thirdparty/`): a game gets raylib
  through `rmp/<module>.h`, and was told its rmp include was unused and
  raylib.h missing. `tests/game/` is in that database from the first build:
  `game_test` is defined in every tree, out of `all` without `BUILD_TESTS`
  (Omar, 2026-12-08). An error clangd shows "in included file" from a
  framework header is the toolchain -- a clangd older than the compiler and
  its STL, or a gcc it may not ask -- and TECHNICAL.md says which clangd.
- **A map draws what the camera shows, and nothing is baked** (Omar,
  2026-10-31). `Scene` hands `Tilemap::draw(area)` its camera's view: LDtk's
  tiles through 16x16-cell chunks, a Tiled layer through its range of cells;
  solidity is one table folded from every source when the map is read. No
  render-texture baking. Measured on a 400x400 map: 87 ms a frame whole, 0.25 ms
  culled, the same pixels (`ui_render_test`).
- **The behavior catalogue takes the game's common pieces, and the editor
  configures them** (Omar, 2026-10-31): Area, Hitbox, Collectible, Shooter,
  Orbit, Animator, Draggable, Patrol, Pathfind (and `rmp::find_path()`), Chase
  and StateMachine, with these rules: `object.enable<B>(false)` pauses a
  behavior's hooks but `_end`; an Area tells enter, stay, exit, inside and
  outside, and what it saw is published the moment the collision pass ends,
  so a scene's `_update()` reads the last pass (Omar, 2026-12-12, #89);
  a Spawner's positive `max_alive` is a strict bound, a wave too, and a
  spawn past it inside `on_spawn` comes back inert -- never added, drawn or
  readied, `alive()` false, freed with the frame (Omar, 2026-12-12, #92); a Hitbox does the damage, and a Health's `hurt_by` does not count an
  object that has one; the behaviors a level designer places have
  `B::from(const MapObject &)` reading fixed field names, written above each in
  `rmp/behavior.h`.
- **A window out of sight costs nothing, and pausing on focus is the game's
  choice** (Omar, 2026-11-01). A minimized desktop window draws nothing and
  sleeps between frames while the world, the music and the clock go on -- no
  `#if`: the web and the phones pause a hidden app themselves. `[window]
  pause_unfocused` (off by default) stops the scenes, the clock and the sound
  while the window has no focus, keeps the last picture, gives the top scene
  `_suspend()`/`_resume()`, and the first step back is 0.
- **A desktop whose vsync nothing waits for gets a cap, said once** (Omar,
  2026-12-11). `[window] vsync` with `fps = 0` trusted the driver to wait for
  the refresh; WSLg, a remote desktop and a driver set never to wait do not,
  and a game there drew hundreds of frames for each the screen showed -- a
  moving box flashed and tore into bands, while every frame read back was
  drawn right. After 30 frames the clock (`watch_vsync()`,
  `src/rmp/app/clock.cpp`) takes the median of 31 drawn in a row; under half a
  refresh, the game is capped at the screen's rate (`SetTargetFPS`) and a
  WARNING says so -- a condition of the machine, so a `TraceLog`, never
  `RMP_REPORT_ONCE`. Never under a fixed step, on the web, the phones or DRM,
  or on a screen whose rate nobody reports.
- **Every text the framework draws is an `rmp::Text`, and a literal translates
  itself** (Omar, 2026-11-01). `rmp/text.h`: the literal's words are its key in
  `resources/lang.tsv` (a column per language) and `resources/lang/<code>.tsv`
  (one per language), merged; a string made at runtime is shown as it is, and a
  value that changes goes in a `{placeholder}`; plurals are CLDR's, `|` between
  the forms; the language is the system's, `rmp::lang::set()`'s (saved) or
  `[lang] default`, es-MX falling back to es. A widget's identity is the key,
  never the translation. `rmp text scan` adds rows and never deletes one;
  `rmp text check` holds the tables to `[lang] languages`. A font per language
  in `[lang] fonts`. The window's title is not translated. Right-to-left and
  complex shaping are out.
- **Dialogue is Yarn Spinner 3, in .yarn files, compiled by the framework's own
  C++** (Omar, 2026-11-01 and 2026-11-06). `rmp/dialogue.h`: a port of the
  official compiler and machine (MIT), held to Yarn Spinner's own test cases
  (`tests/dialogue/yarn/`; what does not pass yet is in
  `tests/dialogue/yarn_unsupported.txt`, a list that only shrinks). No dialogue
  written in C++, no JSON or TSV dialogue; Ink comes in through
  `tools/ink_to_yarn.py`. A line's `#line:` id is its translation key. No Python
  at runtime: `[dialogue] build` compiles at load ("runtime") or into the game
  with `rmp_yarnc` ("embedded", desktop builds), "auto" for debug and release.
  The presenters are rmp::ui widgets (DialogueBox, DialogueBubble,
  DialogueStage), and `rmp::behavior::Talker` starts a conversation.
- **A game's Yarn talks to its C++ through typed calls, waits, bound
  variables and two checks** (Omar, 2026-11-07). `on_function("has_item",
  [&](std::string item) -> bool {...})` and `on_command("walk", [&](std::string
  who, float speed) {...})` take their types from the lambda, and a call of the
  wrong count or kind is a mistake said once, never a call; a command's handler
  calls `wait(seconds)` or `wait_until(done)` and the dialogue holds until it is
  over (`<<wait 2>>` too, when the game has no "wait"); `bind("$gold",
  player.gold)` makes a declared $variable the game's own, never copied and
  never in `save()`; `start()` names every function the script calls and
  nothing registered. `rmp yarn check` compiles every .yarn against the C++'s
  typed functions (a stage of `rmp test`); `rmp yarn ysls` writes the
  `rmp.ysls.json` the Yarn Spinner extension for VS Code reads. No function
  overloading in our Yarn. The presenters give each `Speaker` a box, a name
  plate and a voice, lay the Box out (portrait side, name on the frame, where
  the choices go), point a bubble's tail at its speaker, slide the Stage's cast
  in and bring the speaker forward, and `dialogue_line()`/`dialogue_choices()`
  are the pieces of a presenter of the game's own.
- **Android's release hides what it does not export, and collects what
  nobody reaches** (Omar, 2026-11-07). raymob links all of `src/` into one
  shared library, and a shared library keeps every symbol it exports: with
  default visibility a game that never loads a dialogue carried the Yarn
  compiler, +25 % of each ABI. The release compiles the game and raylib with
  `-fvisibility=hidden` and sections, and links with `--gc-sections`
  (`raymob/app/src/main/cpp/CMakeLists.txt`); what Java or the system looks
  up by name says `JNIEXPORT` (`ANativeActivity_onCreate`, raymob's
  callbacks), which keeps it exported. arm64-v8a went from 3091080 bytes to
  1108688, measured with the image's NDK r28.
- **The first scene is made with the window open, and a load before it is
  said** (Omar, 2026-11-08). `RMP_GAME` calls `open_window()` before it makes
  the first scene, so a texture, a font or a sheet in a scene's members loads
  like one in `_ready()`. A texture, font or sheet asked for before the window
  opened (at namespace scope, in a global's constructor) has nothing to draw:
  `open_window()` names the first one through `RMP_REPORT_ONCE`, and a run that
  never opens a window -- every unit test -- never hears it.
- **Things live in folders by what they are** (Omar, 2026-11-08). `src/rmp/`
  has a folder per module, named like its header (`app/`, `scene/`,
  `assets/`, `ui/`, `dialogue/`, ...), with only `internal.h`, which they all
  share, at the top; `include/rmp/` stays one header per module. A game's
  `resources/` is kept in folders by kind -- `sprites/`, `maps/`, `audio/`,
  `fonts/`, `dialogue/`, `locale/` and so on -- and every loader takes the
  path below `resources/`, written with `/`, the same on every target: loose
  in development, in the pack a release ships (`tools/rres_pack.c` runs
  inside `resources/` and stores each file under that path), on the web,
  Android and iOS; a map's tilesets and external levels are read from the
  map's own folder. The examples keep the `resources/` they have for now
  (Omar, 2026-11-08); `tests/` stays as it is.
- **`src/main.cpp` is a dozen lines and ends at `RMP_GAME(MainMenuScene);`**
  -- phase 4 did that, and it stays that way. The user's game lives in
  `src/scenes/` and `src/objects/`; new mechanics go to `examples/`, never here.
- **`examples/` is where to go big.** They double as tests. Every example is a
  mini-project (`src/main.cpp`, `include/` when it has headers, `src/scenes/`
  when it has more than one scene, `resources/` when it brings art), built as
  a CMake target and **booted headless with a screenshot** by the `examples`
  job. `rmp example <name|path>` builds and runs one. **Omar's machine must
  not compile them constantly**: they are out of `rmp test` (about half a
  minute warm); `rmp test examples` runs `tools/examples_build.sh`, the same
  script CI runs -- its `boot` half, then its `e2e` half, which CI runs side by
  side in the `examples` and `e2e` jobs.
- **A game in `examples/games/` is playable from start to finish** -- win,
  lose, play again -- or it does not belong there. The job boots them all and
  the screenshot says whether they look like games; four of the six sat broken
  for a phase behind a syntax-only check, and that is what this rule is for.
- **The games, menus, scenes and input are played from scripts, and their
  frames compared exactly.**
  `tests/e2e/<area>/<name>.e2e` is what a player presses, frame by frame
  (`press`/`release`/`tap KEY_*` or `GAMEPAD_BUTTON_*`, `click x y`, and
  `type "..."`: one frame's characters for the text field that has the
  keyboard, a tap of `KEY_BACKSPACE` taking one off, and no `#`, which starts a
  comment even between the quotes), what the screen must show
  (`shot <name>`) and which scene is on top (`expect scene <Class>`), to `end`.
  `e2e_<area>_<name>` is the example as it ships plus `tests/e2e/driver.cpp`,
  which installs itself before `main()`: every frame exactly 1/60 s and
  `rmp::random` at seed 1 (`src/rmp/app/clock.cpp`), rmp::input AND the UI's
  navigation and pointer fed from the script, saves in a fresh folder, no sound
  device. A shot must match `tests/e2e/golden/<area>/<name>/<shot>.png`
  **exactly** (Omar, 2026-10-11: a tolerance only for a shot that proves it
  needs one, with the reason) -- enforced inside the pinned image, where
  `examples_build.sh` sets `RMP_E2E_COMPARE=1`; anywhere else it is reported. A
  failure is `E2E FAIL <line>: <reason>`, a non-zero exit, and
  expected/actual/diff in `build/examples-check/e2e/`, which the `e2e` job
  uploads. Goldens come from the image only -- `tools/dev_shell.sh bash -c
  'python3 tools/configure.py && ./rmp test e2e-update'`; the script and the
  driver refuse it elsewhere -- and every picture that changed is looked at
  before it is committed. Every example of `games/`, `ui/`, `scenes/` and
  `input/` has a script or a line in `tests/e2e/pending.txt`, which only shrinks
  (`E2eScriptsTest`, `PENDING_CEILING`, 0 since every one has a script);
  `ads/`, `assets/`, `platform/` and `plain_c/` are `NOT_PLAYED` with the reason
  in the test, and a new area is one or the other. On every frame the driver
  fails a control the example laid out outside its window and in no scroll area
  (`controls_out_of_reach()`; an `rmp::ui::at()` box whose point is off the
  screen draws nothing and takes nothing, so it is not one), and a mistake of
  the game's that the framework
  reports during a run (`RMP_REPORT_ONCE`) fails the script at `end`, a line
  each, in the log's words. Every shot has a golden, every golden a shot, and
  CMake refuses a script that plays no example. A script that cannot win a game
  is news about the game: Breakout's ball outran the paddle and Invaders' last
  alien landed before a ship could reach it, and both were fixed in the game.
  An e2e run's ceiling is 600 s (`E2E_LIMIT` in `examples_build.sh`), a boot's
  180, and the scripts are played side by side, one per processor (or
  `CMAKE_BUILD_PARALLEL_LEVEL` of them, when it is set), the most frames first -- each has its own folder, and a frame is 1/60 s whatever the
  load, so that changes the wait and nothing drawn. In CI they are the `e2e`
  job's (`examples_build.sh e2e`), beside the `examples` job, which builds and
  boots everything else (`examples_build.sh boot`) and plays none of them.
- **Coverage is a ratchet, measured in the image.** `rmp test coverage`
  (`tools/coverage_check.sh`; the framework-only `coverage` job, which a release
  waits for) builds the unit tests, the layout test and `tests/input_play.cpp`
  with clang's source-based coverage -- `RMP_COVERAGE` links `librmp.a` whole,
  so a file no test reaches shows at 0% instead of missing -- and
  `tools/coverage_report.py` holds two lists. `tools/coverage_floor.txt` is each
  `src/rmp` file's line coverage, rounded down, and only rises: below its line
  fails, two points over it fails too (raise the line in the commit that earned
  it), a file with lines and no line fails, and a source file missing from the
  report fails unless it has no code of its own (`cjson_impl.c`).
  `tools/untested_api.txt` is the public functions of `include/rmp/` no test
  calls (clang's AST of the headers against the demangled profile; a template
  counts when any instantiation runs), and only shrinks: a new one fails --
  write the test -- and a listed one a test now calls, or that is gone, fails
  until its line goes. Both gate only inside the pinned image, where they were
  measured; elsewhere they print. `bash tools/coverage_check.sh --update` there
  raises the floors and drops what is called; it never lowers a floor or adds a
  function -- that is a hand edit a reviewer reads. Lines no test can run go
  between `// RMP_COVERAGE_OFF(<why>)` and `// RMP_COVERAGE_ON` and are counted
  apart. The probe fails, never skips, without compiler-rt or with llvm tools of
  another release. A new `src/rmp` file needs its floor line in the same commit.
- **The deep campaign searches for what nobody wrote a test for, and only
  ratchets.** `tests/deep.cmake` (one OPTIONAL line in `CMakeLists.txt`, so a
  game has none of it) builds `property_test` -- RapidCheck, vendored
  FRAMEWORK_ONLY and stripped by `rmp new` with its licence row and pin -- and
  one `fuzz_<name>` per `tests/fuzz/<name>.cpp`, libFuzzer where clang has
  compiler-rt and `tests/fuzz/replay_main.cpp` elsewhere. `tests/property/gen.h`
  is the generators every property shares (NaN, infinities, denormals, values
  past `int`, NUL inside a string, Values deeper than a save reads back);
  `tests/property/check.h` is the doctest integration (RapidCheck's own does
  not compile). `tools/fuzz.sh replay` fails unless every committed input --
  `tests/fuzz/corpus/<name>/` and `regressions/<name>/` -- ran. `tools/mutation.sh`
  is Mull (the C++, in the image) and mutmut (the Python, on a copy of the
  tracked tree; a test loads the tool it tests as `tools.<name>`, the name
  mutmut records hits under); each module's `tests/mutation/floors/<module>.txt`
  holds a floor that only rises (the score rounded down to 5) and equivalent
  mutants with their reasons, a list that only shrinks; every file of `src/rmp/`
  is in one. `tests/campaign_test.py` holds all of it: inputs for every target,
  the corpus under 2 MB, a floor for every file, every public function of
  `include/rmp/` covered by a property (`// covers: <function>`) or in
  `tests/property/waivers.txt`, which only shrinks, and **no `throw` under
  `src/rmp/` or `include/rmp/`** -- RapidCheck's `RC_ASSERT` throws, and that
  is allowed in its test binary and nowhere else (Omar, 2026-10-10). A push runs
  the deterministic half (`rmp test property`; the `deep` job: those gates, the
  gcc-sanitized unit and layout tests, RapidCheck at a fixed seed, Hypothesis
  derandomized, every committed fuzz input replayed); `.github/workflows/deep.yml`
  runs the search every night (fuzzing, random seeds) and every Sunday (every
  mutation module), only on this repository, and what it finds is an issue
  labelled `nightly-finding`, one per signature (`tools/finding.py`), with the
  command that replays it. **Those issues are taken first.**
- **`rmp` is the one command, and a game is a copy made from a list.**
  `tools/rmp.py`, behind `rmp` (POSIX sh), `rmp.ps1` and `rmp.cmd`, builds,
  tests and ships; `rmp help` lists it all, and every gate is a stage of
  `rmp test`. `rmp new DIR` copies what `INCLUDE` in `tools/rmp.py` names and
  nothing else, so a new tracked file fails `ManifestTest` until it is
  classified -- `INCLUDE` when a game needs it, `FRAMEWORK_ONLY` with the
  reason when not -- and a file a game's CI names outside a framework-gated
  step has to be included (`CiModeTest`). `ci.yml` is the same file in both
  but for the block between its `[ci] on_push` markers, which
  `configure.py` writes from the `.toml` (push and pull_request, or tags
  only) and `--check` compares; what a game lacks is gated on
  `needs.config.outputs.framework`, never cut out of a copy, and the
  `rmp_new` job makes a game from every commit and runs its checks on it --
  `[ci] on_push = false` too, and the red of a `ci.yml` that disagrees.
  A game gets `tests/game/` (doctest, built with its `src/` into
  `game_test`, `rmp test unit`), and the framework runs the same folder
  against the demo game, so doctest ships with every game.
  **`new`, `install` and `update` are global commands** (`GLOBAL_COMMANDS`):
  they act on the framework that ships the `rmp` being run and are never
  handed to a game's copy, which refuses `install` and `update` -- a game
  keeps the framework it was made with.
- **`rmp` dies with a traceback when a program it starts prints bytes that
  are not UTF-8** (Omar, 2026-11-20): the one exception to "a sentence, never
  a traceback" (R7). `subprocess.run(text=True)` decodes strictly, so a git
  answering with a folder name that is not UTF-8 raises `UnicodeDecodeError`,
  and nobody reads that output with `surrogateescape` to spare it. The
  properties of `tests/rmp_property_test.py` draw a program's output as text a
  strict decode can give, and never this case.
- **Never put secrets in the TOML** — no keystores, no tokens, no passwords.
  Variables yes, secrets no. The PAT can write repo variables but not secrets.
- **Commits are plain and in Omar's name.** No `Co-Authored-By`, no extra
  trailers: the identity is already configured as his.
- **Only interrupt him** for a serious problem, an architectural decision, or
  something wrong with GitHub. Otherwise execute the whole plan.
- **Write to Omar in Spanish.** Code, comments and docs are in English.
- The canary workflow must only ever run on `omardev29/rmp`.
- **A new header has to be a part of the framework you can name.** `rmp::ui`,
  `rmp::assets`, `rmp::input` — a module the user can decide to use or not.
  Anything else goes into a header that already exists. Splitting is what makes
  this opt-in: you take the ecosystem or you take one piece. Splitting for
  tidiness only taxes the user, because **every header is something they have to
  know exists**, and the count of includes a game needs is a number that should
  go down over time and never up.
- **Our headers do not include each other.** A header under `include/rmp/`
  forward-declares rather than including another `rmp/` header; where a type
  by value makes that impossible (`scene.h` needs `Object` and `Tilemap`), it
  includes it and says at the top why it could not be avoided. If two of ours
  need each other, one of them should not exist. **This is not a rule about
  the STL or about third-party headers, and there never was one** -- Omar said
  so on 2026-09-22 when the smart-pointer work asked: `<memory>`, `<vector>`,
  `<string_view>`, `raylib.h`, `raymath.h`, use what the job needs. What the
  rule buys is that a header can grow without dragging the rest of the
  framework into every translation unit that touches it. Cost is still
  measured and written down, not forbidden (gcc 16, best of five: an empty
  file 6 ms, `<memory>` 221, `<functional>` 131, `<vector>` 97, `<string>`
  147, `<string_view>` 77).
- **`rmp/config.h` is in every public header, and the user never types it.**
  It is the one exception to the rule above, and it earns it by measurement:
  one include -- `rmp/generated/config.h`, the `#define`s the `.toml` hands the
  code, which includes nothing -- and 27 ms against an empty file's 28.
  `tools/header_check.sh` compiles every
  `include/rmp/*.h` on its own against `RMP_WINDOW_WIDTH`, so a new header that
  forgets it fails the build instead of handing somebody an undefined macro.
- **An invalid `.toml` has to fail in `configure.py`, in second one, and say
  where.** Not at `cmake --preset`, not at `rmp deploy`, not on a runner
  twenty minutes in. The error names the **exact line**, what is wrong, and what
  to do instead. Every combination that cannot work is a rejection with a
  reason, and every rejection has a test in `tests/configure_test.py`. A config
  mistake that reaches the compiler is a bug in `configure.py`, not in the
  config.
- **Target names are `<os>-<arch>-<libc>-<env>`, and each segment is only there
  when it can differ.** `linux-x64-glibc`, `linux-x64-musl`,
  `linux-x64-glibc-drm`. `windows-x64` and `macos` stop early because Windows
  has one C library and macOS is universal.
  - **libc** is a segment because musl and glibc are two libraries, not two
    versions of one: a glibc binary does not start on Alpine and a musl binary
    does not start on Debian. Naming only the exception (`linux-x64` +
    `linux-x64-musl`) makes the reader know that no suffix means glibc, and
    that is knowledge the name should carry instead.
  - **env** is the windowing system. `drm` today; `wayland` and `x11` when
    raylib ships native backends for them. It is absent when the binary carries
    all of them and picks at startup, which is what GLFW does now.
  - It IS more to read than `linux-x64`, and that is the trade: a longer name
    that says what it is, against a short one that requires knowing what it
    leaves out. Renaming is cheap while nobody has scripts pinned to the old
    ones, and it stops being cheap later.
  - **The CI jobs carry the same names**, minus the `linux-` that the workflow
    file already says: `x64`, `arm64`, `musl-x64`, `riscv64`, `drm-x64`,
    `drm-arm64`, and `-run` after the ones a second job boots in a container
    (`musl-x64-run`, `drm-x64-run`). A job
    called `musl` when the target is `linux-x64-musl` is a name that has to be
    translated every time somebody reads a red run, and the arch it leaves out
    is the one thing you want to know when a second musl target appears. The
    artifacts keep the full name, because they are what the user downloads.
- **A Linux job downloads nothing. That is what the image is for.** Every
  compiler, tool and library the Linux jobs need lives in
  `ghcr.io/omardev29/rmp-image-build`, pinned by digest — cmake, ninja, zig (with
  its libc++ cache already warm), upx, butler, actionlint **and shellcheck**
  (without it actionlint never reads a `run:` block and says green to
  everything; the hosted runners ship it, the image did not until 2026-09-23),
  PyYAML, the X11/GL/Wayland and DRM headers; and since 2026-10 the test
  toolchain -- LLVM 18 with compiler-rt (the sanitizer, libFuzzer and coverage
  runtimes; the clang before it had none, so nothing sanitized could link),
  cppcheck, Mull, Hypothesis/mutmut/pytest from a hash-locked file -- and a
  Gradle home at `$GRADLE_USER_HOME` warmed for the wrapper, AGP and AdMob
  SDK, so the Android job builds `--offline` (amd64 only; a step first proves
  the wrapper's Gradle is in it, and `[android] gradle_offline = false` is a
  game's way out). Each of those is a pin that `versions_check.sh` compares
  with the running image's manifest. The digest lives in
  `thirdparty/FROZEN_VERSIONS.md` and in every workflow that names the image --
  `ci.yml`, `web-backends.yml`, and `deep.yml` three times (a job's
  `container:` cannot read `env`) -- and `versions_check.sh` reads every
  workflow and fails if any two disagree. Bumping it: push the
  image repo's main (the PAT cannot open a pull request there; a dispatch on
  a branch builds and verifies both architectures and publishes nothing), let
  its workflow build each architecture on a runner of its own -- arm64 on
  `ubuntu-24.04-arm`, not QEMU -- verify each natively, and publish the list
  only once it holds exactly those two; read the list's digest from the
  summary. Changing a Gradle dependency of the app means an image warmed for
  it. A download at job time is a single point of failure that no
  amount of version pinning fixes: the sha256 can be right and the network still
  be wrong, and then twenty minutes of matrix die for a reason that has nothing
  to do with the code. Adding a tool means bumping the image and its digest in
  **both** `ci.yml` and `thirdparty/FROZEN_VERSIONS.md` — `versions_check.sh`
  fails if they disagree. `tools/` scripts use the image's copy when it is on
  `PATH` and download only as a fallback, so they still work on a laptop.
  The same rule covers what a job STARTS a binary on: `musl-x64-run` boots the
  musl build on `ghcr.io/omardev29/rmp-image-run-alpine` (`alpine/` in the image
  repo: Alpine 3.20.10 by digest, Xvfb, Mesa's llvmpipe and the X libraries
  GLFW opens, amd64 only, proved at build time by drawing a triangle under
  xvfb-run), never on Docker Hub's `alpine` with an `apk add` at job time, and
  every container there runs with `--network none`. Its digest lives in TWO
  places -- `RUN_IMAGE` in `_linux.yml`'s `musl-x64-run` and
  `run_alpine_digest` in `thirdparty/FROZEN_VERSIONS.md` -- and
  `versions_check.sh` fails if they disagree; bumping it is a push to `alpine/`
  on the image repo's main, which `alpine-image.yaml` builds, verifies at its
  digest and only then tags. No workflow pulls from anywhere but ghcr.io:
  `NoDockerHubImageTest` reads every `image:`, `container:`, `uses: docker://`
  and `docker`/`podman` run/pull/create (a `$VAR` followed to where the file
  sets it), and an image from elsewhere needs an `ALLOWED` entry that says why.
  **The canary's `future` jobs are exempt from both** (Omar, 2026-12-08): each
  week they build the framework, a game `rmp new` makes and its tests in
  Fedora rawhide, Arch and Debian sid, on the newest Windows runner (Visual
  Studio's cl and clang-cl, LLVM's newest clang, MSYS2's newest gcc) and the
  newest macOS runner (its newest Xcode, Homebrew's LLVM), and with the newest
  emsdk, the newest CMake and Python with every `DeprecationWarning` an
  error -- each in configurations of the `.toml` that reach the edges: every
  `[dev] compiler` of its platform, every `[windows]`, `[linux]` and `[web]`
  backend, Wayland alone, mold, lld, tcc (`.github/scripts/future_config.py`
  sets them and reads them back). A toolchain that will break the build is
  seen years before a player's machine has it. And `future-python` runs the
  Python suites -- every stage of `rmp test` that is Python through and
  through, `config`, the campaign's gates and the Hypothesis properties -- on
  every CPython from `rmp`'s floor (3.11) to the next one in pre-release
  (Omar, 2026-12-12): in the pinned image, whose tools the suites call, with
  the CPython, PyYAML and Hypothesis uv fetches that week, and every
  DeprecationWarning an error (`rmp ci future python`). What they test is what those
  projects publish, so they install it at job time and pull the
  distributions' images (their `ALLOWED` entries); nothing depends on them,
  and triage does not wait for them (`FutureCanaryTest`).
- **Test exhaustively, to the point of paranoia. Assume nothing.** Anything
  that can be tested is tested, and the test asserts what actually happened and
  not that a command exited 0 — this repository has shipped a job that went
  green having run none of its script, a test binary that compiled without
  being in the binary, and a 105-test suite that quietly ran 72. For every
  option: the valid values, every invalid one, the wrong *type* (an array where
  a string goes — that crashed five checks with `TypeError`), the empty value,
  the combination that cannot work. For every gate: prove it fails on the thing
  it was written for, not just that it passes today. A test you have not seen
  go red is not a test, it is a hope with a name.
- **Every deterministic mistake must be catchable by a gate, not by memory.** This
  is Omar's rule and it is the one that compounds. If a class of bug can be
  described precisely, something automated should reject it — a clang-tidy
  check, a validate() branch, a test, a grep in the lint job. The evidence is
  from this repository: `A && B || C` was written, fixed, and then **written
  again in seven more places** two rounds later. The note here used to say
  actionlint caught it; it does not (shellcheck's SC2015 fires only on
  degenerate forms), and the audit of 2026-09-22 found two live instances —
  so it is `tools/shell_pattern_check.sh` now, in `rmp test` and in `lint`,
  and it went red on those two the day it existed. A line continued with `\`
  is read as one: `A && B \` over `|| C` passed it until 2026-10-11 (shellcheck
  says SC2015 there, and nothing ran shellcheck over `tools/` until 2026-12-10;
  the lint job does now, over every script of `tools/` and `tools/ci/`). The
  same gate refuses, under pipefail, a pipe into a reader that stops early --
  `head`, `grep -q`, `-m`, `-l` (Omar, 2026-12-10): `printf '%s\n' "$out" |
  grep -q X` answers no when grep finds X first and the writer dies of SIGPIPE
  with the rest, status 141 -- examples_build.sh's e2e verdict failed
  `ui/11_localization` 3 runs of 5 on GitHub's runner that way, with the mark
  in its log, after the shape had been fixed twice one line at a time. Write
  `grep -q X <<< "$out"`, `<<< "$(cmd)"`, or `sed -n '1,Np'` for `head`.
  Two disagreeing checks on
  `[dev] compiler` would have made `mingw` unusable, and the configure tests
  found it the day they existed. A context window ends; a gate does not.
- **Every release binary has a size budget, and growing it is a decision.**
  `tools/size_budget.txt` holds the size of each binary a release ships -- per
  target, one per ABI for Android, unpacked and after UPX -- with the commit it
  was measured on, and `tools/size_check.py` holds it there in a step of every
  release job, right after the binary is final. Within 1.5 % of its line,
  either way, passes in silence; past that it passes with a warning -- in the
  log and on the run's summary page -- that names the new number; past 10 % it
  fails (Omar, 2026-10-11: failing at 1.5 % was too rigid). Over is a growth
  nobody wrote down, under a stale line that would hide the next one.
  Every check prints its measured line in the file's own format, pass or fail;
  after a run, `gh run view <run> --log | python3 tools/size_check.py --update -`
  is the one commit. `?` is a size nobody has measured -- macOS and the BSDs
  build only in CI -- and fails its job until it is filled. UPX packs the copy
  in `package/`, never `build/release/<name>`, which stays the binary the linker
  wrote. A game starts without a budget (`rmp new` does not copy the file): its
  jobs print the lines and say so, and the day it commits one it is held to it.
- **`[upx] enabled`'s default is exactly the targets whose packed binary CI
  starts**: linux-x64-glibc, linux-arm64-glibc, linux-x64-musl (on Alpine,
  under Xvfb) and linux-x64-glibc-drm (on vkms). Each of those jobs unzips the
  archive it ships and starts what is in it; `UpxDefaultIsWhatCiStartsTest`
  holds the default to the workflows, both ways.
- **linux-riscv64-glibc is packed only when a game names it** (Omar,
  2026-11-15, undoing his 2026-10-11 decision to pack it by default). UPX
  5.2.0's riscv64 stub dies with SIGTRAP on every kernel before 6.3 -- RISE's
  boards run 5.10, and so do most RISC-V boards' vendor kernels:
  `memfd_create(MFD_EXEC)` is EINVAL there, and the riscv64 stub's own
  `upxfd_create` (`riscv64-linux.elf-fold.S`) returns the error as a
  descriptor where amd64's and arm64's try again without the flag. QEMU ran it
  on the host's kernel and never saw it. A patched stub is not ours to ship:
  UPX's licence exception covers only the unmodified one, and a game is not
  GPL. So it is in no default and no group (`UPX_BY_NAME_ONLY` in
  `configure.py`), and a game whose players run 6.3 or later may name it in
  `[upx] enabled`, which `configure.py` says with a warning.
- **linux-riscv64-glibc is built on RISC-V, and the cross build is its
  fallback** (Omar, 2026-11-14 and 2026-11-15). `[ci] riscv64` names the
  board: `"rise"` (the framework's) a RISE runner (`ubuntu-24.04-riscv`, real
  hardware the RISE project lends to open source through its GitHub App),
  `"cloud-v"` a Cloud-V Milk-V Pioneer (`[self-hosted, milkv-pioneer]`,
  through Cloud-V's GitHub App) -- the native way for a private repository, a
  game's -- and `"cross"` no board. Both boards run the one `riscv64-native`
  job inside `ghcr.io/omardev29/rmp-image-build-riscv64` (`riscv64/` in the image
  repository, built and verified on RISE; Ubuntu 24.04 riscv64 at the build
  image's apt snapshot, so the binary is the cross build's: one size line, one
  glibc floor); a board without Docker fails its first step. It is the one job
  allowed `continue-on-error` (`NoJobLevelContinueOnErrorTest.FALLBACKS`): a
  board is a gift, and when it fails, or none is ever given, the `riscv64` job
  -- the cross build under QEMU -- runs, ships, and says on the run's summary
  that it fell back. `rmp new` writes `"cross"`: a game's repository has
  neither app until its author installs one. `rmp deploy` warns, and still
  tags, when `"rise"` is set on a repository that is private or whose
  visibility it cannot tell (gh when it is there, GitHub's public API when
  not): RISE lends its boards to open source. A job with no board waits in
  GitHub's queue, up to 24 hours, before the fallback runs.
- **Debug is sanitized, Release is hardened, and both are measured.** Every
  framework Debug build -- the library, the examples, every test binary -- runs
  under ASan and UBSan (LeakSanitizer too, on Linux) because the framework's
  `[dev] sanitize` says `["address", "undefined"]`; `cmake/sanitize.cmake`
  probes that the runtime really runs before it trusts it, and
  `-DRMP_SANITIZE=OFF` turns it off only to measure. A game gets `sanitize =
  []`: off, its choice. CI sets `RMP_REQUIRE_SANITIZERS=1`, so a runner that
  cannot run them fails at configure instead of testing nothing in silence. A
  timing check needs an `RMP_SANITIZE` allowance: ASan makes the unit tests 3.4 times slower (5.5 s, then 18.6 s). A ratio of
  two timings reads the time the thread ran (`CLOCK_THREAD_CPUTIME_ID`), the
  fastest of each size's passes, with the sizes measured in turn: on the wall
  clock, a load that came between the two measurements set the ratio, and
  `tests/behavior_test.cpp` failed 4 runs of 16 with busy neighbours on its core. All of this is the desktop: Android
  and iOS build through their own projects, and get none of it. On Windows,
  clang and clang-cl give LLVM's sanitizers only with the release C runtime
  and their own ASan DLL, so a sanitized Debug build there links `/MT`, hands
  clang-cl's runtime to the linker as the driver itself would
  (`_rmp_windows_clang_link`, `-###`), and gets the DLL copied beside every
  executable; both went unsanitized in silence until the canary's Windows
  jobs showed it (Omar, 2026-12-08: `WindowsClangRuntimeTest`, `ClangClTest`).
  The builds for Microsoft's ABI define `_CRT_SECURE_NO_WARNINGS` (Omar,
  2026-12-08): `fopen` and `getenv` are what every other runtime has. And cl
  compiles with `/utf-8` (Omar, 2026-12-09): without it cl reads a source and
  writes its literals in the machine's code page, and a `[window] title` with
  an accent reached the .exe as other bytes ("?" for a capital I with an
  acute, on a Western one). cl alone -- clang and clang-cl are UTF-8
  already, and clang's own driver takes `/utf-8` for a file -- and
  `src/rmp/app/app.cpp` refuses to compile where a literal is not UTF-8
  (`MsvcUtf8Test`).
  LSan suppressions (`cmake/sanitizer_hooks.c`) name only a library of the
  OpenGL implementation or of a GPU's driver seen leaking in a real run (the
  entry below) -- never our code, never another dependency's -- and today
  there are none. Every target built from our sources gets `rmp_apply_warnings`
  (`-Wall -Wextra`; `WarningsOnOurCodeTest` finds one that does not), every
  vendored include is `SYSTEM`, and the framework's own checks build with
  `RMP_WERROR`. clang-tidy reads our `.c` too. Release flags are adopted only
  when they cost 3 % or less of the unpacked binary, measured on the shipped
  build: FORTIFY_SOURCE, the stack protector, stack-clash protection and the
  library assertions went in at +2.0 % together. **PIE is the one exception**,
  on by Omar's decision (2026-10-10) at +5.5 %: without it ASLR moves
  everything but the executable. Most of the cost is `.rela.dyn`, which DT_RELR
  would pack but only from glibc 2.36, and the floor is 2.28;
  `-DRMP_RELEASE_PIE=OFF` only to measure.
  `binary_check.py elf` reads RELRO, BIND_NOW and the NX stack off every Linux
  binary before UPX.
- **No memory is lost, whoever lost it** (Omar, 2026-12-11). Every definite
  or indirect leak in a game's process is fixed: in our code, in raylib, GLFW,
  RGFW, miniaudio, in any library raylib brings or the process loads. The one
  exception is a leak inside the OpenGL implementation or a GPU's driver (Mesa,
  NVIDIA's, AMD's, Apple's): that one is suppressed by the library's file name
  in `cmake/sanitizer_hooks.c`, with the run that showed it -- its full stack,
  so that no frame of ours is between the call and the driver -- named in the
  comment. Memory a system library keeps until the process ends ("still
  reachable": PulseAudio's client library, which miniaudio loads, keeps its
  caches to the end) is not a leak. LeakSanitizer holds every Debug run to it;
  valgrind 3.22 over the unit tests and every example, headless and through
  GLFW and Mesa, found none of ours on 2026-12-11.
- **`[dev] sanitize = ["valgrind"]` puts every Debug program rmp starts under
  memcheck** (Omar, 2026-12-11). It is no flag of the compiler: CMake leaves
  the build as it is and defines `RMP_SANITIZE_VALGRIND` -- never
  `RMP_SANITIZE`, which says a sanitizer's runtime is linked, and
  `src/rmp/app/console.cpp` calls it. `rmp run`, the programs of `rmp test`,
  the smoke's two boots, `rmp doctor report` and `tools/examples_build.sh`'s
  boots start under `valgrind --leak-check=full
  --errors-for-leak-kinds=definite,indirect --error-exitcode=99` (`VALGRIND` in
  `tools/rmp.py`; `ValgrindRunTest` holds the script's copy to it), and the
  smoke reads memcheck's reports as it reads ASan's. Never beside "address",
  which replaces malloc too (`configure.py` refuses it); beside "undefined" it
  is fine. Linux and FreeBSD: elsewhere `configure.py` warns and the programs
  start without it, and a machine without valgrind is told once -- except
  under `RMP_REQUIRE_SANITIZERS=1`, which refuses. Each night `rmp ci nightly
  valgrind` (`tools/ci/nightly.sh`) runs the unit tests and every example's
  boot under it, with the .toml put back however the run ends; the build
  image carries valgrind and `libc6-dbg`, whose symbols valgrind needs to
  start at all, and what memcheck finds is a finding of kind `valgrind`
  (`tools/finding.py`). rr is listed by `rmp doctor` and is not in the image
  (Omar, 2026-12-11): it needs the processor's counters, which GitHub's
  runners and WSL2 do not give. `rmp run rr` records the run with it into
  `build/rr/` (Omar, 2026-12-12), debug unless `release` is said too, for
  `rr replay build/rr/latest-trace` -- rmp has no replay command of its own; it is the
  developer's tool, never CI's, so `RunRrTest` stands in for it, and under
  rr the leak check is off: LeakSanitizer stops the process with ptrace,
  which rr holds. `rmp run release` plays the release. And `[dev] sanitize =
  ["thread"]` is ThreadSanitizer (Omar, 2026-12-12), for the races between the
  game's thread and the audio thread miniaudio runs our callbacks on: never
  beside "address" or "valgrind", which keep the heap their own way; beside
  "undefined" fine; refused on Windows, which has no runtime for it. Each night
  `rmp ci nightly tsan` runs the unit tests and every example's boot under
  `["thread", "undefined"]`, the .toml put back however it ends, and what it
  finds is a finding of kind `tsan`. The image's clang 18 needs ASLR off for
  TSan on GitHub's kernels, so the run is under `setarch -R`, and its job in
  `deep.yml` alone runs its container with `--security-opt
  seccomp=unconfined`, which lets that personality() call through.
  `tests/race_canary.cpp` is the probe that it reports a race in our code
  (`tests/sanitize_test.cpp`) -- a program of its own: a thread in
  `sanitizer_canary` made its LeakSanitizer probe miss its leak at half the
  sizes of the environment. `rmp doctor report` runs the game's debug
  build 600 frames with every allocation's whole stack and writes
  `build/report/report.txt` -- the machine, its display and GL variables (a
  fixed list, `REPORT_ENV`: the environment can hold a token), glxinfo, the GL
  packages, the frames a second, the log and any sanitizer's report whole --
  for a run on a machine nobody here can reach.
- **Ownership is RAII, everywhere, public headers included.**- **Ownership is RAII, everywhere, public headers included.** No owning raw
  pointer, no bare `new`/`delete`/`malloc`/`free` under `include/rmp/` or
  `src/rmp/`; `tools/ownership_check.sh` is the ratchet and its exception list
  only shrinks. **No raw pointer and no C string in a declaration a game can
  name**: a value, a `T &`, `std::span`, `std::optional`, two overloads, or
  `rmp::Ref<T>` (`object.h`) for a reference that may be empty --
  `if (auto h = obj.get<Health>()) h->hp -= 1;` -- and `std::string_view` in,
  `std::string` out. `tools/pointer_check.py` (`rmp test pointers`) reads the
  headers' AST and fails a public one; a pointer in `detail::` or a private
  member goes in `tools/pointer_ratchet.txt` with its reason, and that list
  only shrinks. `rmp::Handle<T>` is what you keep across frames. `Callback<A...>` stays
  instead of `std::function` on purpose: `std::function` requires copyable
  callables, and a lambda that captures a `unique_ptr` would stop compiling.
  And no raylib `Load*`/`Unload*` outside the six files that own what it makes
  (`ownership_check.sh` O2, the names read live from `raylib.h` and
  `rres-raylib.h`). And cute_aseprite's two loads only in
  `src/rmp/assets/animation.cpp`, whose `load()` hands it what `prepare_aseprite()`
  walked (O3; the two tests that read its pictures back are listed with their
  reasons).
- **The style guide is checked, and what the tree still owes it is written
  down.** Omar's rules of 2026-10-10 are three things: checks in `.clang-tidy`
  (two of them `CustomChecks`, which run only with
  `--experimental-custom-checks` -- without the flag clang-tidy registers
  nothing and says nothing); text rules in `tools/style_check.sh` (S1-S9, every
  `#if` branch, `++i` included); and `tools/cppcheck_check.sh`. What clang-tidy
  still finds is `tools/lint_debt.txt` (`check file count`): `rmp lint` fails a
  warning nobody owes, a count that grew and a count above what is left; `bash
  tools/lint.sh debt` lowers it, and nothing is ever added. A new warning is
  fixed, or carries `NOLINT(check)` with its reason. Clang's lifetime safety
  analysis is part of it (Omar, 2026-12-12): `tools/lint_debt.py` hands the
  image's clang-tidy 22 `-Xclang -fexperimental-lifetime-safety
  -Wexperimental-lifetime-safety`, `.clang-tidy` reports it with
  `-Wdangling*` and `-Wreturn-stack-address`, and what it finds is fixed --
  its first run found `Scene::spawn` returning a reference it read through a
  local, now the one `detail_spawn()` hands back. Every build of our code
  asks the compiler for each lifetime warning it takes (Clang's `-Wdangling`
  family, gcc's `-Wdangling-pointer=2` and `-Wdangling-reference`), and from
  Clang 22 for the analysis too, once a probe shows it catching a dangling
  pointer; under RMP_WERROR, errors like every warning
  (`LifetimeWarningsTest`). cppcheck has zero findings
  in `src/rmp`; a suppression is inline, `// cppcheck-suppress id ; why`, and
  one that matches nothing fails -- but for the few checks
  `tools/cppcheck_check.sh` turns off whole, each with its reason there. Two rules have no check, and are review
  questions: `const` on a by-value parameter in a definition (clang-tidy 22
  does not look at parameters), and `constexpr`/`consteval`/`constinit`
  wherever possible. The game's own code is not held to any of it but
  cppcheck: a game gets `.clang-format`, not this `.clang-tidy`, and
  `rmp test cppcheck` over its own code alone (Omar, 2026-12-12) -- `src/`
  but `src/rmp/`, `tests/game/` and the headers they reach, never
  `include/rmp/` or `thirdparty/` -- failing on a finding as the framework's
  does, required in its CI.
- **We are built on raylib, and the copy we ship is modified.** The zlib
  licence does not ask us to say "based on" instead of "uses"; what its
  clause 2 does require is that an altered copy be plainly marked, so
  `thirdparty/raylib/PATCHES.md` exists (clay, cute_tiled, raylib-cpp and
  raymob have one too) and no document may describe the vendored raylib as
  unchanged. **A new dependency is a licence decision**: it gets a row in the
  components block of `THIRD_PARTY_LICENSES.md` or `tools/license_db.py --check`
  fails; copyleft (LGPL included -- no dynamic linking on iOS or static musl),
  non-commercial and unknown fail; a zlib or Apache component is either
  pinned unmodified by sha256 or marked modified with a `PATCHES.md`. The
  shipped `LICENSES.txt` is generated from that same block, per family, and
  goes next to the binary, into the APK and into the iOS bundle.
- **The framework warns once, through `RMP_REPORT_ONCE`.** A diagnostic the
  game can trigger every frame (an action nobody defined, a `pop()` with
  nothing underneath, a tag not in the sheet) goes through
  `rmp::detail::report_once()` in `src/rmp/internal.h`, keyed by call site
  (and by value with `RMP_REPORT_ONCE_KEYED`), never through a hand-rolled
  `warned` flag. `[dev] strict = true` makes the first one abort a debug build.
  A debug build also draws each one on screen as a `rmp::ui::notify()` (the
  report sink `begin_run()` installs) -- in an e2e shot too -- and a boot that
  reported one fails: `rmp test smoke`, a game's included, every boot in
  `examples_build.sh`, `render_check.sh`, `shipped_check.sh` and every boot step
  CI runs under a frame budget (`tools/ci/linux.sh`, `tools/ci/windows_native.ps1`, the iOS
  simulator's) require `RAY_TEST_REPORTS=0` -- a game in plain C, with no
  `src/rmp/`, prints no count and is spared (`EveryBootRequiresNoReportTest`).
  The web boots with no frame budget and prints none.
  **That is for mistakes in the GAME.** A condition of the MACHINE -- no sound
  device, a portable build in a read-only folder, a disk that refused a write --
  is a plain `TraceLog`, said once by the state that remembers it (`attempted`,
  `chosen`), and never `RMP_REPORT_ONCE`: strict would abort a correct game on a
  CI runner or a player's locked-down PC. Each such line says why in a comment;
  "fixing" one into `RMP_REPORT_ONCE` breaks strict mode. And a READ never
  reports at all -- `rmp::Value` reads through a path that creates nothing.
- **On a Linux console with no desktop, rmp builds for DRM/KMS** (Omar,
  2026-10-11). `session_of()` in `tools/rmp.py` decides, in this order:
  `RMP_DRM=1` or `0` (anything else refused by value, by rmp and by `install.sh` before it clones); not Linux, the desktop;
  `DISPLAY` or `WAYLAND_DISPLAY`, the desktop; SSH, the desktop and it says so;
  `XDG_SESSION_TYPE=tty`, DRM; a virtual console (`/dev/ttyN`) as the terminal,
  DRM. Debug and release go to `build/debug-drm` and `build/release-drm` (presets
  of their own, never a desktop cache), X11 is never asked for -- not by CMake,
  not by `install.sh`, which lists libdrm, gbm, EGL and GLES instead -- and Debug
  stays sanitized. `rmp run` asks `/dev/dri` and `/dev/input` before it starts the game -- the
  cards raylib tries, in its order, taking the first it can open that answers
  `drmModeGetResources()`, and says which -- and, refused, gives the two ways out: sudo this once, or the `video` and
  `input` groups and a new login. **rmp never runs sudo unless `sudo` was typed**
  (`rmp run sudo`: the build as you, `sudo -- GAME` said and run -- and still
  refused, before sudo asks for a password, when there is no card or something
  else holds it) **and never builds as root**: under sudo (`SUDO_USER` with
  euid 0) every command but `help` and `clean` is refused, in `main()` before
  anything runs (`ROOT_COMMANDS`) -- `rmp test`'s config stage writes the
  generated files before any build; root with nobody behind it, a container,
  builds. The installer's no-sudo rule is unchanged. A game run with sudo
  saves as root, and logs where. The terminal comes back however the game
  ends: `src/rmp/app/console.cpp` from inside, `rmp run` from outside (SIGKILL).
  `drm-x64-run` runs `./rmp run` on vkms with `XDG_SESSION_TYPE=tty` and no
  display, in a game's CI too -- whose `[dev] sanitize` is `[]`, so only the
  framework is held to the sanitizers' line there -- and is the only real
  proof: nothing here may start a DRM binary on a developer's display -- the
  tests use a fake `/dev`, a stand-in for the master probe and
  pseudo-terminals.
- **One fast lane per TWO stages; a debug lane when it is red; the full
  matrix once, at the very end of the plan** (Omar, 2026-10-11). Stages are
  integrated two at a time and pushed together, so one fast lane covers both.
  When it is red, the fix is checked on a **debug lane**: a dispatch limited to
  the platforms involved, `gh workflow run ci.yml -f
  targets=linux-x64-glibc,windows-x64,macos` -- Linux, Windows and macOS by
  default, `android` or `ios` added only when the bug is there. `-f targets`
  takes a comma-separated list of targets and groups (`configure.py --only`,
  every wrong item refused with its position), builds exactly those, and runs
  every framework job beside them (`lint`, `tidy`, `examples`, `e2e`, `deep`,
  `coverage`, `docs`, `rmp_new`). The full 17-target matrix (~20 minutes) runs
  once, when the plan is done. The BSDs are best effort: a failure there after
  a green fast lane is a **PSB** — a platform-specific bug — and the history of
  this repo says those are cheap to fix once and never come back. Running the
  whole matrix between every phase costs more time than the PSBs do.

## Open problems

Each entry is a problem nobody has solved yet: what is known, what was ruled
out, and how to go about it. **When one is solved, its entry is deleted from
this file in the same pull request** -- a caveat below is only kept when the
lesson outlives the fix.

Nothing is open today: the last entry, the `console` and `core` mutation
shards losing GitHub's runner, was the cores the runner pipes to
systemd-coredump, which a core limit of 0 does not stop and 1 byte does
(`bounded()` in `tools/mutation.sh`).

## Caveats that have already cost time

- **riscv64's fallback runs under QEMU, in the build image.** When no board
  answers, the `riscv64` job starts the archive it ships with the image's
  `qemu-riscv64-static -L /`: the sysroot is the image's riscv64 multiarch
  packages (glibc, the X libraries GLFW opens, libglvnd, Mesa), the X server is
  the image's amd64 Xvfb (X is a socket), and the GL is riscv64 Mesa's llvmpipe
  inside the emulated process (`LIBGL_ALWAYS_SOFTWARE=1`). Ten frames take
  about 5 s cold; a second start in the same container is 3 s faster (Mesa's
  shader cache), so time it in a fresh one. GLFW dlopens most X libraries and
  carries on without one -- with no libXrandr the game passed every marker --
  so the step asks for each by name and `Riscv64StartsUnderQemuTest` holds
  that list to GLFW's sources. It proves the code, the C library and the
  libraries it opens work on RISC-V; it is not a RISC-V machine's caches or
  timing.
- **One clock, or no two runs draw the same frame.** `step_delta()` lives in
  `src/rmp/app/clock.cpp`, the framework's one `GetFrameTime()`, and the UI's
  `frame_time()` is `frame_delta()`: what the scenes were handed -- or, with no
  runner stepping (rmp::ui in a plain raylib loop), the frame raylib timed,
  clamped the same way: that loop's menus never faded and its notices never
  went. The UI read raylib's clock itself, so under a fixed step its menus
  faded and repeat-scrolled by wall time. A game that reads `GetTime()`/`GetFrameTime()`
  cannot be scripted -- the platformer's flag did.
- **A script can press only what the game reads through rmp::input or
  rmp::ui.** Under PLATFORM=Memory raylib's own key and mouse state never
  changes: `assets/01_loading` and `ads/01_interstitial` read raylib directly
  (neither is played: `NOT_PLAYED` says why), a script types into a text
  field with `type "..."` (the field reads `read_typed()`, the UI's seam), and
  the UI reads the wheel itself, so a script scrolls a list by moving the
  focus. `nav_from_keys()` and `nav_from_pad()`
  (`ui/internal.h`) are the one keyboard and gamepad mapping, shared by
  `nav_from_raylib()` and the driver. Space and Enter press the focused control
  of a menu on top: a script that taps a game's Space under a pause menu
  resumes it. `seam_check.sh` keeps no debt: `ui/controls.cpp` came off its
  list in phase 14, and any read of the clock, the devices or the screen there
  is red (`SeamCheckTakesNoDebtTest`).
- **The input of frame N+1 is set at the end of frame N, and frame 0 has no
  edges.** So a script's input starts at frame 1, and a tapped key needs a frame
  up before it can go down again; the grammar refuses each of these with its
  line.
- **A frame under the software renderer and ASan costs 30-45 ms with raylib
  at -O0** -- a game's, in the image; a UI frame 60-150 ms, and the
  platformer's, top-down's and the runner's 125-160. So the examples' headless
  build (`examples_build.sh`, and nothing else) compiles raylib's renderer --
  `rcore.c`, which carries rlgl and rlsw, `rshapes.c`, `rtext.c` -- at -O2
  `-ffp-contract=off`, still sanitized (`RMP_RAYLIB_OPTIMIZED`): a frame costs
  about a fifth, and every one of the 72 e2e shots it was measured on was byte
  for byte what -O0 draws. Pong's script took 85 s at -O0 and 17 s this way,
  in the image; the platformer's took 527 s on the runner at -O0, near its
  600 s ceiling, and 143-174 s this way on a loaded machine.
  `-ffp-contract=off` is not optional: without it -O2 may fuse a multiply and
  an add, rounded once, where -O0 rounds twice. Every other Debug build -- the
  render check's golden hash included -- is -O0 throughout. A Pong point is 75
  frames. A script proves its paths and stops.
- **`wants_pointer()` is asked before the frame's UI exists, and answers for
  the pointer now.** A scene's `_update()`, an action by name, and an
  RMP_ENTRY_POINT's code above `begin()` all ask first. It answered with last
  frame's answer -- where the pointer was -- so a finger that lands without
  hovering reached the game through a button (`ui/05_inventory`'s script). Each
  pass records where it takes the pointer (`claims`, `ui/context.cpp`);
  `run_pointer_lands_on_interface` holds it.
- **A UI taller than its window is a bug at every size.** The scale keeps
  proportions, so `ui/04_settings`' Apply and half of `ui/06_style` were
  unreachable on any 16:9 window. Lay out in two columns, or put the page in a
  `scroll()`, which follows the focus once per move.
- **A test that does not draw cannot find a renderer's bug.** The platformer's
  bot plays its levels without drawing them, so nothing had drawn a bat under
  ASan until its e2e script did: raylib's software renderer read one texel past
  a texture at u or v of exactly 1 (`rlsw.h`, our own patch, PATCHES.md;
  `tests/rlsw_test.cpp`). That test compiles a second copy of rlsw, and the
  coverage build -- the one `unit_test` whose raylib is PLATFORM=Memory, and so
  carries rlsw too -- links both: the copy's two functions rlsw.h defines
  without `SWAPI` are renamed in `tests/rlsw_sample.c`, or the link fails.
- **llvm-cov has two line counts.** `llvm-cov report` and the html index count
  a line once per function that maps it -- a lambda's lines twice -- while the
  per-line export counts each line of a file once, and a macro's lines in the
  file that defines it (`src/rmp/internal.h` has 8: `RMP_REPORT_ONCE`). The
  floors are the export's.

- **A CustomChecks query fails in silence.** Its regex takes no C escapes --
  `"\\.h$"` matches nothing, write `[.]` -- and a query that does not parse is
  one `warning: 1:1: Error parsing ...` line with exit 0, after which the check
  never runs. `lint_debt.py` fails on that line, and `ClangTidyGuidelineTest`
  shows each custom check firing on a probe.
- **A `//` comment that ends in a backslash takes the next line with it.** gcc
  says `-Wcomment`; clang and clang-tidy never do, so a lint run and a clang
  build are clean over a lost line. `tools/style_check.sh` S9.
- **`misc-const-correctness --fix` writes `T const`, and is sometimes wrong.**
  It produced `const char const *`, a `const Object *` that `push_back` could
  not take, and a test's mutable `char` buffer turned const. Read every fix;
  `rmp fmt` does not move the const back to the left either.
- **`std::array<T, N>{...}` with too few initialisers fills the rest with
  `T{}`** -- `nullptr` for a pointer, silently. A literal table lets the
  compiler deduce its size (`std::array{...}`, or `std::to_array`).
- **cppcheck 2.13 ignores `-isystem`**, so `tools/cppcheck_check.sh` hands it
  the compile database with `-isystem` rewritten as `-I`; and without
  `-D__cplusplus=202002L` it explores a configuration with no C++ at all and
  takes raylib.h's C `bool` for ours.

Each of these was a real bug, found by reproducing rather than by reading.

- **C++20 requires designated initialisers in declaration order.** `{ .grow_y =
  true, .width = 8 }` does not compile. This has bitten twice. Option structs are
  ordered the way they will be written — sizing interleaved by axis
  (`grow_x, width, grow_y, height`), then appearance, then identity.
- **Clay measures a text a word at a time, and a space alone.** It adds the
  pieces up; `DrawTextEx()` puts a letter spacing between every two letters of
  the line, the spaces' included, and raylib's `MeasureTextEx()` counts it only
  inside what it is given -- so every space lost two spacings and a two-word
  menu line ran past its buttons. `measure_text()` (`src/rmp/ui/context.cpp`)
  gives each letter the spacing before it but the first of its line, and
  rounds each piece up to a 64th of a pixel so Clay's sums are exact (a padding
  added and taken off again made 222.6 into 222.59999, and the line wrapped);
  `tests/property/ui_text_prop.cpp` holds it to `DrawTextEx()`. And Clay emits
  a line of length -1 for a word too wide for its box followed by `" \n"`:
  `render.cpp` draws nothing for it.
- **Clay does not copy strings.** It keeps the pointer and reads it during
  `Clay_EndLayout`. Every string that goes in is interned into a frame arena on
  the way through, so `text(std::to_string(score))` is safe.
- **`Clay_GetElementId` and `Clay_GetElementIdWithIndex(…, 0)` hash
  differently.** There is exactly one id scheme in the codebase and it is
  `WithIndex`. Mixing them means an element created one way cannot be found the
  other way.
- **Clay emits `RECTANGLE` in addition to `IMAGE`** for an element with a
  background colour, and the rectangle comes *after*. An image tint put there
  paints a flat square over the picture; ours travels via `userData`.
- **A Clay floating element captures the pointer by default.** An invisible
  layer over the viewport -- an overlay's veil at dim 0 -- hid every scroll
  area under it from Clay, which decides by what is under the pointer where
  the wheel and a drag go. What floats and only claims the game's input is
  `CLAY_POINTER_CAPTURE_MODE_PASSTHROUGH`; `claim_pointer_over_painted()`
  takes the input from its render command whatever Clay does.
- **rlgl keeps ONE set of `BLEND_CUSTOM` factors, and they are the game's.**
  Framework code never calls `rlSetBlendFactors`: the backdrop turns blending
  off for its one copy instead, and `ui_render_test` holds a game's custom
  blend across a blurred frame.
- **A GLSL program is one version.** An ES fragment shader beside raylib's 330
  vertex shader does not link ("all shaders must use same shading language
  version"), so the blur brings its own vertex shader in its own dialect --
  and with both halves one version, Mesa takes GLSL ES 1.00 and 3.00 under the
  desktop's context, which is how `ui_render_test` builds and draws the shader
  a phone and a browser use, on llvmpipe.
- **On Android and DRM, `[window] stretch` is raylib's letterbox whatever it
  says.** raylib keeps `GetScreenWidth()` at the size `InitWindow()` asked for
  and scales that to the display itself (`SetupFramebuffer()` in
  `rcore_android.c` and `rcore_drm.c`), so the framework never sees a window of
  another shape there: EXPAND does not expand, and NONE is letterboxed too. The
  desktop and the web follow the mode. Left as raylib does it by Omar's
  decision (2026-10-11): changed only when a real game needs EXPAND on a
  phone. And raylib has one scissor: an object's own
  `BeginScissorMode()`/`EndScissorMode()` in its `_draw()` ends LETTERBOX's cut
  (`world_clip()`, `src/rmp/scene/scene.cpp`) for the rest of that scene's world.
  And `Camera::zoom` multiplies the stretch's scale: a zoom worked out from
  `GetScreenHeight()` every frame scales the world twice under LETTERBOX and
  EXPAND -- the site's tutorial did it in five pages, in a game `rmp new`
  letterboxes. A constant zoom and the stretch (the platformer) is the shape.
- **`rlGetActiveFramebuffer()` answers 0 under OpenGL ES 2.0, whatever is
  bound.** It asks for `GL_DRAW_FRAMEBUFFER_BINDING`, which ES 2.0 has not.
  `ui/backdrop.cpp` asks `GL_FRAMEBUFFER_BINDING` itself in an ES 2.0 build
  (WebGL 1, Android at ES20, DRM) -- the framework's one direct GL call -- to
  see a scene that drew through its own render texture under a blur. Only the
  matrix compiles that line, and no job runs it.
- **A bilinear downsample averages every texel only at exactly half the
  size**, read at the target's texel centres. Read at a quarter it skips three
  texels of four, and at 45 to 23 it drifts: the blur halves the frame down
  step by step to twice the small picture, so every pixel counts once.
- **Debug and release each have a folder, and `build/` itself is never a
  build.** They shared `build/`, and a reconfigure does not take the compiler
  back out of the cache: `[dev] compiler` is written with `FORCE`, so `rmp build
  release` after `rmp test` built with clang instead of the platform default --
  not what CI ships. It surfaced as `libraylib.a: file format not recognized`,
  because clang's `-flto=thin` leaves bitcode in the archive where gcc's
  `-flto=auto` leaves ELF. Now the `debug` preset is `build/debug` and `release`
  is `build/release` (and switching rebuilds nothing); `CMakeLists.txt` refuses
  to configure `build/` itself, before anything else runs; and the first `rmp`
  command that configures removes what an older checkout left at the top of
  `build/`, once, saying so, keeping the other folders. `BUILD_DIRS` in
  `tools/rmp.py` lists every folder anything writes under `build/`, and the
  layout gate in `tests/rmp_test.py` fails on a workflow, a tool or a page that
  names any other -- the game, `unit_test` or a `CMakeCache.txt` straight under
  `build/` -- however the path is put together. The `[dev] compiler`
  `FATAL_ERROR` stays, for a release configured by hand into a debug folder.
- **CMake's IPO is per target.** A test target that links raylib in a release
  tree needs the same `INTERPROCEDURAL_OPTIMIZATION` or it cannot read the
  archive. `rmp build`/`rmp build release` also build only the game target now.
- **MSYS2 is Windows, and neither language agrees by default.** `platform.system()`
  there returns `MSYS_NT-…` or `MINGW64_NT-…`, not `Windows`; and in MSYS2's MSYS
  environment CMake sets `MSYS` and `UNIX` but **not `WIN32`**. Both spellings
  rejected `[dev] compiler = "mingw"` on a real Windows box, in the shell that
  ships `x86_64-w64-mingw32-gcc`, saying mingw only makes sense on Windows.
  `on_windows()` in `configure.py` and `if(NOT WIN32 AND NOT MSYS AND NOT CYGWIN)`
  in CMake.
- **mold links ELF and nothing else** — `mold --help` prints its own target list
  and there is no PE/COFF or Mach-O in it. It cannot work on Windows or macOS,
  ever. `find_program(mold)` finding a binary there means nothing.
- **A linker that exists is not a linker you can use.** GCC's `-fuse-ld=lld`
  needs an `ld.lld` driver on `PATH`, not just `lld`, and MSYS2 ships one
  without the other — a clean configure and then a link error about `ld` that
  names neither lld nor the setting that asked for it. The choice is verified
  with `check_linker_flag`, which is why `cmake/generated/dev_linker.cmake` is a
  separate file included **after** `project()`: checking means compiling. And a
  linker that links the check's program can still fail the game: Homebrew's
  ld64.lld linked it and then could not link GLFW's Cocoa code, on the
  `objc_msgSendClass$` stubs clang 23 emits -- so `auto` keeps Apple's ld on
  macOS, as the `.toml` always said it did (`MacosAutoLinkerTest`).
- **A vendored header goes on FOUR include lists, not one.** The `rmp` library
  target in `CMakeLists.txt` carries the one list every CMake target (the game,
  the tests, every example) inherits; Android builds through
  `raymob/app/src/main/cpp/CMakeLists.txt`; iOS through a generated Xcode
  project whose `HEADER_SEARCH_PATHS` live in `tools/configure.py`; and the
  MSVC syntax pass over `examples/` in `tools/ci/windows_native.ps1` has its own. cute_aseprite
  and cute_tiled went into the first one only, and the matrix came back with
  `fatal error: 'cute_tiled.h' file not found` from iOS and
  `'cute_aseprite.h' file not found` from Android — twenty minutes after the
  push, because getting three of four looks exactly like getting four until
  something else says otherwise. Then `rmp/math.h` needed the BARE
  `thirdparty` root (it includes `<raylib-cpp/Vector2.hpp>`) and three of the
  lists lacked it, so that header did not compile on Android, iOS or MSVC and
  nothing said so. Gated in `tests/configure_test.py`: every directory under
  `thirdparty/` holding a header, and the bare root, must appear in all four,
  and `ci.yml`/`tools/rmp.py` may not grow their own `-I` list again.
- **`xvfb-run` must not be a container's PID 1.** `sh -c 'a && b'` execs `b`, so
  in `docker run alpine sh -c 'apk add ... && xvfb-run game'` (how `musl-x64-run`
  used to start it) xvfb-run was PID 1
  and hung: Xvfb came up and the game never started (xvfb-run waits for Xvfb's
  SIGUSR1), and `timeout` could not end it, because busybox's execs what it runs
  and PID 1 ignores a SIGTERM it has no handler for. `docker run --init` puts an
  init there: five seconds instead of a job timeout. Found by running the
  workflow step itself under podman; `RunJobsStartTheShippedBinaryTest` keeps it.
  The init is the engine's own (docker-init; podman's catatonit), so
  `rmp-image-run-alpine` does not carry one. A game as PID 1 is the same trap, and
  it came back twice in one day (drm-x64-run's new steps, musl's headless
  boot), so `GameContainersHaveAnInitTest` now holds every container a
  workflow starts a game in to `--init` -- and a `podman run` typed at a
  prompt needs it as much: `bash -c '... && xvfb-run ...'` hung three agents'
  runs on 2026-10-11, one for 70 minutes.
- **A probe proves only what it exercises.** The sanitizer probe linked a C++
  program with no polymorphic type, so it never asked for UBSan's vptr handler
  -- which NetBSD 10's GCC 10.5 runtime does not have -- said "address,
  undefined", and the game's link failed in the VM on
  `__ubsan_handle_dynamic_type_cache_miss_abort`. It calls a virtual function
  now, and a runtime without the C++ half keeps the rest of UBSan with
  `-fno-sanitize=vptr` and says so; `SanitizerProbeReachesVptrTest` builds that
  runtime on Linux, a stub of libubsan without the vptr symbols.
- **NetBSD's ASan will not start with ASLR on.** "This sanitizer is not
  compatible with enabled ASLR", at boot, after a clean link -- NetBSD gives a
  program ASLR unless its ELF note says otherwise. `cmake/sanitize.cmake` runs
  `paxctl +a` on every sanitized executable after its link and on the probe
  before it runs (`NetbsdAsanRunsWithoutAslrTest` holds both halves; the NetBSD
  job is what proves them).
- **A boot proves what the machine had, not what the binary needs.**
  `musl-x64-run` called booting the headless build in a bare Alpine "the proof
  that it needs nothing but musl"; that build is a static PIE (zig links it
  static when nothing dynamic is linked) and would have booted on any Linux.
  What a binary asks the system for is written in it: `binary_check.py elf
  --musl` reads PT_INTERP and every DT_NEEDED -- musl's loader for the machine
  and musl's `libc.so`, or static and neither -- on the headless build before
  it boots, and on the dynamic release in `musl-x64` before UPX packs it (a
  packed ELF has UPX's headers, not the linker's).
- **A boot gate that ignores the exit status passes a leak.** LeakSanitizer
  reports when the process exits -- after the game has printed
  `RAY_TEST_DONE_FRAMES` and every marker a gate greps for -- and a sanitizer
  that stops the program does it with a non-zero status and a report on
  stderr. `render_check.sh` and the smoke step keep the exit status and fail on
  `ERROR: AddressSanitizer`, `ERROR: LeakSanitizer` and `runtime error:`;
  `|| true` after a game launch is the bug.
- **A marker that only ever prints is not a gate.** `SmokeTest_ReportBoot()`
  logged `RAY_TEST_BOOT_OK` unconditionally, so on the DRM job it printed it
  straight after raylib printed `Failed to initialize EGL device` and `Failed to
  initialize platform`. There was no window at all, and the string every CI job
  greps for said the game had booted. It checks `IsWindowReady()` now. All
  seventeen targets go through that function, so the gate was blind everywhere and
  was found by the one platform that could not start. And a boot that said
  `RAY_TEST_BOOT_FAIL` still ended with status 0, so a step that read the status
  passed it: `end_stop()` ends such a run with 1 where a status is read, and
  `drm-x64-run` starts the DRM archive with no card and requires both.
- **A BSD job can go green having run almost none of its script.** The same
  syntax error that made FreeBSD and NetBSD exit non-zero made OpenBSD's `sh`
  exit **0**, so that job passed after printing one `echo` and stopping — a
  green that proved nothing, which is worse than a red. The VM script's last
  line, `tools/render_check.sh`, now writes `build/memory/.rmp-render-complete`
  from inside itself, and a following step checks for it, because nothing
  inside a script can catch its own early exit.
- **The BSD jobs' inline script has a SIZE LIMIT.** `cross-platform-actions`
  carries it into the VM through `cpa.sh` and cuts it off somewhere between 4.8
  KB (worked) and 5.6 KB (did not). Both failures looked like something else:
  one cut landed inside a quoted string and came back as `Unterminated quoted
  string` on an unplaceable line, the other landed where the script happened to
  parse, so the shell hit EOF and **exited 0** and the step passed having run
  half of itself. Anything substantial goes in a committed file —
  `tools/ci/bsd_vm.sh` now, the whole of the VM's work — which rsyncs in with
  the workspace, costs one line in the workflow, and can be run on a BSD
  machine instead of twenty minutes at a time in a VM.
- **A game started inside the BSD VM's script eats the rest of the script.**
  cross-platform-actions feeds the step's script to the VM's shell on STDIN,
  and raylib's headless platform (`rcore_memory.c`) polls the keyboard with a
  non-blocking `getchar()` -- and stdio reads a whole buffer from the fd. On
  2026-10-05 `shipped_check.sh`, one line before `render_check.sh`, made a 3.1
  KB script die with `sh: 59: Syntax error: Unterminated quoted string` on its
  last line: the same two symptoms the size limit above was blamed for (a cut
  inside a quoted string, a script that runs out and exits 0), well under that
  limit. Reproduced with ten lines of C doing what `kbhit()` does. Every game
  launch in `tools/` reads `< /dev/null`, and
  `GameLaunchesReadNothingFromStdinTest` fails one that does not. The size
  limit may have been this all along; its gate stays, because it costs nothing.
- **The BSD jobs' script must be pure ASCII.** `cross-platform-actions` carries
  it into the VM through its `cpa.sh` shell and re-parses it there, and a
  non-ASCII byte does not survive: an em dash inside a double-quoted `echo` came
  back as `sh: 83: Syntax error: Unterminated quoted string`, with a line number
  from the generated script and in a step whose real job was to build the game.
  The block that had worked for months contained zero of them. Checked by
  `tools/portable_check.sh`, on the block and on `tools/ci/bsd_vm.sh`, which it
  runs.
- **macOS ships bash 3.2 and always will** (bash went GPLv3). `mapfile`,
  `readarray`, `stat -c`, `grep -P`, `readlink -f`, `nproc` and `sed -i` without
  an argument are all GNU or bash-4 only. `tools/portable_check.sh` rejects them
  in `tools/` and in `rmp`, the launcher; the Linux jobs cannot notice, having
  GNU everything, and the macOS job runs `rmp test config` under `/bin/bash` --
  which reaches only the scripts that stage calls.
- **No iostreams in the library.** One `std::ifstream` in `src/rmp/assets/pack.cpp`
  (Stage E) brought all of iostreams into every release: +19 % on
  linux-x64, +18 % on the web's `.wasm`, +22-26 % per Android ABI, against a
  static libc++. The size budget caught it twenty minutes into CI; C's stdio
  in a `unique_ptr` reads the pack now, and `tools/style_check.sh` S8 refuses
  an iostream header in `src/rmp` and `include/rmp` in a second.
- **A name is a `std::string_view` all the way, and a NUL in it names
  nothing.** Everything that opens a file reads a C string:
  `load_sheet("a.aseprite\0x")` loaded `a.aseprite` and cached it under the
  name cut short, and two action names that differed past a NUL shared one
  report. Every `rmp::assets` loader refuses such a name first (`refused()`,
  `src/rmp/assets/assets.cpp`: empty, one failed load, said once), and a report keyed
  by a name takes `report_once_keyed()`'s `std::string_view` overload, never a
  `.c_str()`.
- **cute_aseprite trusts the file.** It asserts on a broken one, leaks on some
  real ones and loops on linked cels that link in a circle;
  `src/rmp/assets/aseprite.cpp`'s `prepare_aseprite()` walks every chunk first, and
  nothing hands cute_aseprite bytes that did not go through it
  (`ownership_check.sh` O3 refuses a load anywhere but `src/rmp/assets/animation.cpp`).
- **`TakeScreenshot` needs `rlDrawRenderBatchActive()` first**, or the file is
  blank. It also mangles absolute paths.
- **DRM renders a different hash, and that is correct.** `linux-x64-glibc-drm`
  gives a hash of its own where every other target gives `a5fc1872`, because
  it rasterises through OpenGL ES on llvmpipe and the golden hash comes from
  raylib's own software renderer. The pixel count and the coverage ratio are
  identical (`pixels=97702 ratio=0.27139`), which is what says the geometry is
  the same and only the shading differs. Do not "fix" it by copying one hash
  over the other. (The text is measured the way it is drawn since Stage E's
  P7, which moved both hashes; `drm-x64-run` prints DRM's.) And a smoke run
  steps every frame exactly 1/60 s (`app.cpp`, as the e2e driver does): with
  the machine's clock, the fifth frame -- the one hashed -- caught the
  theme's appearing fade wherever that machine had got to, and macOS, whose
  frames took next to nothing, drew another picture (`b526ae51`) from
  Plan 2's styles on until 2026-11-07.
- **CI can run DRM, on a kernel display that does not exist.** `vkms` is
  mainline Virtual Kernel Mode Setting: a DRM device with a CRTC, an encoder and
  a connector and no hardware behind them. Two things it needs, and both were
  found the hard way: the runners' Azure kernel does **not** ship the module
  (`modprobe: FATAL: Module vkms not found`), so `linux-modules-extra-$(uname -r)`
  has to be installed -- the one place a Linux job is allowed to download,
  because nothing depends on that job and the binary is already built and
  uploaded when it starts; and Mesa needs **`LIBGL_ALWAYS_SOFTWARE=1`**, not
  `MESA_LOADER_DRIVER_OVERRIDE=kms_swrast`, which left EGL saying only "Failed
  to initialize EGL device". And the runner has a display of its own beside
  vkms, numbered before or after it as the provider pleases (Omar,
  2026-12-09: the job holds on any provider). On Azure, Hyper-V's was card1,
  which raylib tries before card0, and the console drove it: the job drew
  there and never on vkms. On AWS (from 2026-12) vkms is card1, nothing sets
  a mode on it, and raylib's DRM backend wants a connector with an encoder:
  "No suitable DRM connector found". `tools/vkms_display.py` finds vkms by
  its device's name, gives its connector a mode through the framebuffer the
  kernel made for it (its screen info put back with `FB_ACTIVATE_FORCE`; the
  kernel keeps the mode), and every container gets that card alone, as
  `/dev/dri/card0` (`VkmsDisplayTest`). Nothing of raylib's changes.
- **raylib read a GLFW error raised before its context as the context's**
  (Omar, 2026-12-10: patched in our copy). It checks `glfwMakeContextCurrent()`
  with `glfwGetError()`, which returns the last error not yet read, whoever
  raised it, and GLFW raises a platform error for each input device it cannot
  query -- a node of `/dev/input` that answers no evdev `ioctl`, every device
  under QEMU's user mode: the game stopped at "Failed to initialize graphics
  device", on a player's machine as much as in CI. GitLab's riscv64 job found
  it (its hosted runners show a container the host's `/dev/input`), and
  `/dev/null` bound as `/dev/input/event0` reproduces it natively. The pending
  error is dropped just before the call (`thirdparty/raylib/PATCHES.md`),
  `musl-x64-run` starts the archive a second time beside that node, and
  `StaleGlfwErrorTest` holds both.
- **A window that never opened was closed anyway** (Omar, 2026-12-11: patched
  in our copy). raylib's `CloseWindow()` after a failed `InitWindow()` -- no
  display, no OpenGL 3.3, a driver that refused -- unloaded the default batch
  through OpenGL function pointers nobody had loaded, and the game died of
  SIGSEGV instead of ending with `RAY_TEST_BOOT_FAIL` and 1. RGFW was worse:
  with no X display it dereferenced the NULL inside `InitWindow()`, and its
  minigamepad split its mapping table at eight axes where it has six, so
  UBSan stopped every sanitized RGFW boot. Found asking Mesa for a driver it
  did not have (`GALLIUM_DRIVER=d3d12`); `rmp test smoke` starts the game a
  second time with an empty `DISPLAY` and `WAYLAND_DISPLAY` and holds it to
  `RAY_TEST_BOOT_FAIL` and 1 (`SmokeStepTest`, `thirdparty/raylib/PATCHES.md`).
  The framework's tree builds GLFW only, so RGFW's half was seen by hand.
- **A console's word for itself lies twice.** logind sets
  `XDG_SESSION_TYPE=tty` for an SSH login too, and `startx` keeps the console's
  `tty` inside the X session it starts -- so a display, then SSH, are asked
  before it, and `SessionTest` walks every combination. And `ttyname()` of an
  open `/dev/tty` says `/dev/tty`, not which terminal it is: the controlling
  terminal is named from its device number in `/proc/self/stat`
  (`controlling_terminal()`; virtual consoles are major 4, minors 1-63).
- **raylib's DRM backend breaks the terminal it starts on, and mends it only
  at exit.** `InitKeyboard()` (`rcore_drm.c`) clears `ICANON`, `ECHO` and `ISIG`,
  sets `O_NONBLOCK` -- a flag of the open file the shell shares -- and `K_XLATE`,
  and restores them from an `atexit` handler: a crash, `abort()`, an ASan or
  UBSan report (they `_exit()`) or a kill left the shell typing blind with no
  Ctrl+C. The screen comes back by itself (the kernel restores the console when
  the card's last handle closes; raylib never sets `KD_GRAPHICS`). A handler
  that puts the terminal back must hand the signal to the one that was there --
  ASan's report, the core dump -- not re-raise a kernel fault (returning
  re-executes it), run on an alternate stack (`SA_ONSTACK`: ASan's, or its
  own where nothing set one up, as in a release -- a stack overflow leaves the
  handler no other), and leave an ignored signal ignored; the sanitizers' exit is `__sanitizer_set_death_callback`
  -- and gcc links ASan and UBSan as TWO shared runtimes with a copy of it
  each, so the name reaches ASan's alone and a UBSan report under gcc ran no
  callback: `rmp test sanitize` found it, clang's one runtime had hidden it, and
  libubsan's own copy is asked for by `dlsym`. And a crash test through a null
  pointer never reaches SIGSEGV under UBSan, which stops a null store itself:
  `console_canary` writes to address 16.
- **`os.access` as root is always true.** CI's lint job runs the tests as root,
  so a fake `/dev` made of `chmod 000` files passes there and proves nothing:
  `node_access()` in `tools/rmp.py` is the door the tests stand in for.
- **Pushing cancels an in-flight CI run.** `ci.yml`'s concurrency group is
  `CI-refs/heads/main` with `cancel-in-progress`. It happened twice, the note
  said so, and then it happened a **third** time to someone who had just read
  the note — so it is a gate now: **`rmp push`** refuses while a run is in
  flight and names the run it would have killed. `rmp push force` when killing
  it is what you meant. Three occurrences is where a written caveat stops being
  worth writing and starts being worth checking. With `[ci] on_push = false`
  a push starts no run, so `rmp push` checks nothing -- unless `ci.yml` has
  changes that are not committed, because the run follows the committed one.
- **The installers are read the way the user runs them.** `install.sh` IS the
  shell's stdin under `curl ... | sh`: all of it is one `main()` called on the
  last line, so a download cut short runs nothing, and every command it starts
  reads `< /dev/null`, or it eats the rest of the script (the BSD caveat above,
  again; `InstallTest` runs every tool through a stand-in that reads all of
  its stdin, and dash's read-ahead hides the mistake, so bash is the one
  required to go red). `install.ps1` runs inside the user's own session under
  `irm ... | iex`: it never calls `exit`, which would close their window --
  a failure is a `throw`.
- **A blobless clone of a shallow repository never finishes.** `git clone
  --filter=blob:none` from the shallow `actions/checkout` loops in git's
  promisor fetch ("cannot exec '-c': Argument list too long"), so the CI steps
  that try the installers clone from a one-commit repository made with
  `git archive HEAD`.
- **`Path.resolve()` raises on a symlink loop in Python 3.11 and 3.12**
  (`RuntimeError`; 3.13 gives the path back). `rmp install` meets one where a
  user's `~/.local/bin/rmp` or a PATH entry should be; `resolved()` in
  `tools/rmp.py` is the spelling that survives it.
- **iOS must not call `exit()`** — Apple QA1561: the app "will appear to the user
  to have crashed", and App Review rejects it. `rmp::app::quit()` logs and does
  nothing there; the process-ending path is `rmp::app::detail::exit_process()`,
  used only by the CI smoke test.
- **Android: `android:required` is only valid on `<uses-feature>`**, silently
  ignored on `<uses-permission>`. And the app category is `android:appCategory`
  on `<application>` — putting it in the launcher `<intent-filter>` replaced
  `LAUNCHER` and the installed app had no icon anywhere.
- **NetBSD 10.1's GCC 10.5 reports `__cplusplus == 201709L`** under `-std=c++20`,
  which trips version guards. Clay's is patched, documented at the patch site and
  in `FROZEN_VERSIONS.md`.
- **raylib 6 pans from -1 to 1, with 0 in the middle.** raylib 5 used 0..1 with 0.5 as the
  centre, and that value passed to raylib 6 plays three quarters to the right -- every default
  `rmp::audio::play()` did, and no unit test could hear it. `tests/audio_device_test.cpp` opens the
  real device at master volume 0 and reads the mix back through `AttachAudioMixedProcessor`;
  miniaudio keeps its null backend, so it runs on CI runners too.
- **Probing for a file is not loading it.** `rmp::assets::detail::resource_exists()` once went
  through `fallback_path()`, which counts a miss as a failed asset, and `rmp::audio` probes
  `.wav`, `.ogg`, `.mp3`, `.qoa` in turn -- so a correct game booted with `assets_failed=3`, and
  only on machines with a sound device. Anything that asks "is it there?" builds its own path.
- **cJSON prints numbers wrong and reads them by locale.** Its printer keeps 15 digits when they
  read back "within an epsilon" (2^53 came back as 9007199254740990), and its parser follows the
  C locale, so a game with a German UI could not read `0.5`. `src/rmp/save/save.cpp` writes numbers
  itself (15, 16 or 17 digits, the fewest that read back exactly) and runs every conversion under
  the `"C"` numeric locale for its duration. **`ENABLE_LOCALES` is deliberately NOT defined** in
  `cjson_impl.c`: it was the first fix, and it takes ONE byte of the decimal point -- Pashto's is
  two. cJSON itself stays unmodified; `cjson_impl.c` only sets its nesting limit to 64, the same
  as `rmp::save::detail::MAX_DEPTH` (the web's 64 KB stack overflowed near 400 levels).
- **A new public header needs its line in `tools/header_budget.txt`, measured in the image.** The
  size comparison only gates inside the pinned image, and `rmp/audio.h` reached CI with no line at
  all. A missing or stale line now fails everywhere; the number itself is the `lines` column of
  `podman run ... python3 tools/header_cost.py` against the pinned digest (`--check` prints the
  same table and adds the verdict).
- **One session per working tree.** On 2026-09-27 two sessions resumed the same conversation on
  the same checkout, and one rewrote a test file the other had just written. Before stashing or
  popping, compare against a copy you made yourself.
- **A header's promise is not a feature until a test says so.** `rmp/tilemap.h` said from phase
  10 that the scene "collides against its solid tiles", and nothing did: the collision pass knew
  objects and nothing else. Two phases went by because no game used a map; the platformer of
  12B fell through its first floor. Every behaviour a header comment claims gets a test that
  would fail without it -- `tests/map_collision_test.cpp` is that test now.
- **LDtk can check our LDtk files, and that is how the generated world was accepted.** The 1.5.3
  AppImage extracts with `--appimage-extract`; started with `--remote-debugging-port=9333`
  (Electron 24, so it needs a display: it shows up on Omar's screen) it can be driven over CDP,
  and `page_Editor.ME.onSave()` evaluated inside its main loop saves the project. A generated
  project LDtk refuses fails with a crash page, not a message: the first one was `levelId` in a
  layer instance holding the level's INDEX where LDtk wants its `uid`. Diff what LDtk saves
  against what was generated -- for `world.ldtk` the only difference was LDtk's pixel cache.
- **The UI reads the keyboard through its own seam, not rmp::input's.** `rmp::ui` navigation is
  `nav_from_raylib()` behind `rmp::ui::detail::set_nav_provider()`; feeding keys through
  `rmp::input::detail::set_sample_provider()` moves the player and leaves the menus deaf. A
  headless driver needs both. The first button of a screen is focused already: Enter alone
  presses it.
- **Web has no `while` loop and no `-s ASYNCIFY`.** The browser owns the frame
  loop via `emscripten_set_main_loop`. If you ever put a while loop back you have
  to put ASYNCIFY back with it, and it is expensive. Do not call `SetTargetFPS()`
  on web -- `NoSetTargetFpsOnTheWebTest` walks every `#if` and fails on a call
  the web build compiles (`ui/04_settings` had one). `[window] fps` is the cap,
  and `app.cpp` applies it everywhere else, before `InitWindow` (DRM reads it to
  pick the display mode).

## Verifying

`rmp fmt` and `rmp lint` (both clean is a condition, not an intention — see
below), `rmp test` locally (format, config, the gates — seam, workflows,
portable, shell patterns, naming, style, ownership, pointers, headers, header cost, licences,
repo, size budget, and cppcheck where it is installed (CI requires it) —
each of those gates seen red on a planted copy of the tree (`gates`: `tests/gates_red_test.py`,
whose `GATES` names every `tools/*_check.sh` and fails on a new one until it is planted) —
the configure tests, `rmp` itself, the API-change gate (`api`), the binary readers, the unit
tests in two orders (the `audio: device` suite, which listens to the real mixer for about a
second, only in the first), headless layout, the properties (the
campaign's gates, RapidCheck at its seed, Hypothesis derandomized), the UI on a real GPU
(`ui-render`: a hidden window, the backdrop's blur read back -- under `xvfb-run` in CI),
render and smoke), `rmp test examples` before touching the public API (it builds
and boots all of them with a screenshot each, plays the platformer to the flag at 60 and
240 Hz, and plays `tests/e2e/` -- compared exactly only inside the image), `rmp test coverage`
after adding or testing framework code, `rmp test fuzz` after touching a parser (every committed input replayed under libFuzzer and the
sanitizers), `rmp test sanitize` after touching anything that parses, casts or frees (`rmp test`
already runs the unit tests under ASan and UBSan with the default compiler, because every
framework Debug build is sanitized; `sanitize` is the same under gcc, with `RMP_WERROR` -- the
first run found UB the tests passed over and three tests reading freed memory), and a screenshot
when the
change is visual — looking at pixels is how most of the bugs above were
found. Every stage of `rmp test` has a step in CI -- in the `lint` job (one a game's CI runs too,
for the stages a game has), or in the job of its own that `StagesAgreeWithLintTest.JOBS` names
(`examples`, `coverage`, `deep`; `mutation` is `deep.yml`'s weekly job, a shard a module:
`SHARDED`), or, for one step of a stage, `STEP_JOBS` (`examples_build.sh e2e`, the `e2e` job)
-- and the test checks each stage against that job. `rmp lint` is the `tidy` job. In the image, run
`xvfb-run -a ./rmp test` as CI's lint job does: with no display the desktop smoke dies in
`CloseWindow` under ASan instead of failing with a message. The image-dependent gates (header budget, PyYAML, versions
against the manifest) run for real only inside the pinned image: `podman run
--rm --init -v "$PWD":/work -w /work ghcr.io/omardev29/rmp-image-build@sha256:<digest>
bash tools/<x>_check.sh` is how to see what CI sees.
CI: a push to `main` and a pull request run the fast set (a pull request the `api` job
too), `gh workflow run ci.yml -f full=true` runs all 17
targets, and `-f targets=linux-x64-glibc,windows-x64,macos` the debug lane: those
targets and the framework's jobs. The `docs` job checks `omardev29/rmp-docs` (main) against the commit:
every page's gates and every code block compiled against these headers. It only
warns on a push and blocks a tag's release, so a change to the public API is
followed by the docs change in `../rmp-docs` and a bump of its `FRAMEWORK_REF`
(`python3 tools/build.py check --tier compile` there says what broke).

### Never wait on CI by polling. Put a monitor on it.

A full matrix is ~20 minutes and a BSD VM alone can be 15. Watching it with
repeated `gh run view` calls burns the context window on output nobody will read
again, and the alternative — asking Omar to come back and tell you — wastes his
time on something a machine can watch. **Start a background monitor and keep
working.** Events arrive on their own; the run is watched even while you are
mid-sentence about something else.

The shape that works, and the one to reuse:

```bash
prev=""
while true; do
  s=$(gh run view "$RUN" --json jobs \
        --jq '.jobs[] | select(.conclusion != null and .conclusion != "") | "\(.conclusion)\t\(.name)"' 2>/dev/null || true)
  cur=$(printf '%s\n' "$s" | grep -v '^success' | sort || true)
  comm -13 <(printf '%s\n' "$prev") <(printf '%s\n' "$cur") 2>/dev/null || true
  prev=$cur
  st=$(gh run view "$RUN" --json status --jq .status 2>/dev/null || echo unknown)
  if [ "$st" = "completed" ]; then
    gh run view "$RUN" --json jobs \
      --jq '[.jobs[].conclusion] | group_by(.) | map("\(.[0])=\(length)") | join(" ")'
    break
  fi
  sleep 45
done
```

Five things in there are load-bearing, and each one is a way this goes wrong:

1. **It emits every terminal state, not the good one.** The filter is
   `grep -v '^success'`, so failure, cancelled, skipped and timed_out all
   arrive. A monitor that greps for the success marker stays silent through a
   crashloop, and **silence is indistinguishable from still-running**. Before
   arming one, ask: if this died right now, would anything be printed?
2. **`comm -13` against the previous poll**, so each job is reported once and
   not every 45 seconds. Without it a 20-minute run is forty copies of the same
   line.
3. **A final summary line and a `break`.** The monitor ends itself when the run
   completes; it does not sit armed until the timeout.
4. **`|| true` on every `gh` call.** One flaky request must not kill the watch.
5. **45 seconds.** It is a remote API with rate limits; 5-second polling buys
   nothing because jobs take minutes.

Then, while it runs: **do not poll, do not sleep, do not ask if it is done.**
Get on with the next thing. And remember that `rmp push` refuses while a run is
in flight — if the fix being pushed changes what the running matrix is testing,
`rmp push force` and relaunch is right; if it does not, let the run finish
first, because a cancelled matrix proves nothing.

The same pattern covers anything with a slow, remote, or unobservable end: an
image build in the other repository, a release publishing, a VM that may hang.
Anything with a single, local, fast end — a build that either finishes or does
not — is a backgrounded command with an `until` loop instead, which notifies
once and exits.

**Formatting is enforced.** `.clang-format` and `.clang-tidy` are committed and
pinned to clang 22.1.8 in `thirdparty/FROZEN_VERSIONS.md`; CI runs clang-format in
the `lint` job and clang-tidy in the `tidy` job, and `versions_check.sh` tells you
if your local clang-format is a different version (it would reformat files that
were already correct). Do not hand-format, and do not reformat a file you are not
otherwise changing.

Skills in `.claude/skills/` carry the detail: code style, API design, the
verified Clay facts, and the verification ladder.
