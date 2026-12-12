cmake_minimum_required(VERSION 3.30)

# --- build/ holds the builds, and is not one ---------------------------------
# One folder per build: build/debug and build/release (the presets of those
# names), build/web, build/memory, build/lint, and the ones tools/ makes --
# BUILD_DIRS in tools/rmp.py lists them all. Debug and release shared build/
# itself once, and a reconfigure does not take the compiler back out of the
# cache ([dev] compiler is written with FORCE), so `rmp build release` after
# `rmp test` built with clang instead of the platform default.
#
# What arrives here is a CMakeCache.txt at the top of build/, from a checkout
# older than the split -- building that folder reconfigures it in place -- or
# build/ itself configured by hand, where an IDE may also default to. Refused
# first thing, before configure.py runs and before project() picks a compiler.
file(REAL_PATH "${CMAKE_CURRENT_SOURCE_DIR}/build" _rmp_build_root)
file(REAL_PATH "${CMAKE_CURRENT_BINARY_DIR}" _rmp_binary_dir)
if(_rmp_binary_dir STREQUAL _rmp_build_root)
  message(FATAL_ERROR
    "build/ holds one folder per build and is not a build itself:\n"
    "    cmake --preset debug      ->  build/debug     (rmp build, rmp run, rmp test)\n"
    "    cmake --preset release    ->  build/release   (rmp build release)\n"
    "    and on a Linux console, debug-drm and release-drm -> build/debug-drm, build/release-drm\n"
    "  A CMakeCache.txt at the top of build/ is left from a checkout older than\n"
    "  that, or from configuring build/ itself by hand, and nothing reads it now.\n"
    "  `rmp clean` deletes it with the rest of build/, and so does any rmp\n"
    "  command that builds.")
endif()
unset(_rmp_build_root)
unset(_rmp_binary_dir)

# --- Project configuration --------------------------------------------------
# rmp.toml is the single source of truth for the project's
# identity. tools/configure.py turns it into the files below plus the Gradle
# properties and the XcodeGen spec; none of that is committed, so it cannot
# drift. This has to run before project(), because the project name comes out
# of it.
include(cmake/configure_hook.cmake)
include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/project.cmake")

set(CMAKE_CXX_STANDARD 20)

# i bet you don't want modules here, but if you want, turn this on
set(CMAKE_CXX_SCAN_FOR_MODULES OFF)

find_program(CCACHE_PROGRAM ccache)
if(CCACHE_PROGRAM)
  set(CMAKE_C_COMPILER_LAUNCHER   ${CCACHE_PROGRAM})
  set(CMAKE_CXX_COMPILER_LAUNCHER ${CCACHE_PROGRAM})
endif()

option(PRODUCTION_BUILD "Make this a production build" OFF)

# DRM/KMS. The debug-drm and release-drm presets turn it on, in folders of
# their own -- `rmp` picks them on a Linux console with no desktop (session_of()
# in tools/rmp.py; RMP_DRM=1 or 0 overrides it) -- and the drm-* CI jobs pass it
# to the release preset:
#   cmake --preset release -DRMP_TARGET_DRM=ON
# It picks raylib's PLATFORM=DRM below, which needs libdrm, gbm, EGL and GLES on
# the build machine and none of X11, and /dev/dri and /dev/input on the machine
# that runs it.
option(RMP_TARGET_DRM "Build for DRM/KMS: no X11, no Wayland, straight to the screen" OFF)

# Every example under examples/ as its own executable, next to the game. Off by
# default because a game build has no business compiling twenty examples; on
# for `rmp example`, for `rmp test examples` and for the CI job that boots
# every one of them. See rmp_add_game() below for what an example IS.
option(RMP_BUILD_EXAMPLES "Build every example under examples/ as an executable" OFF)

# [dev] compiler/linker from the config. Deliberately only for development
# builds: CI builds `release`/`web`, so nothing here can change what ships.
# Must precede project(), which is where CMake locks in the compiler.
#
# RMP_DEV_TOOLCHAIN=OFF is for a build that has to choose its own compiler:
# tools/sanitize_check.sh, which needs a compiler with a sanitizer runtime and
# in the CI image that is gcc, whatever [dev] says.
option(RMP_DEV_TOOLCHAIN "Apply [dev] compiler from rmp.toml to development builds" ON)
if(NOT PRODUCTION_BUILD AND RMP_DEV_TOOLCHAIN)
  include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/dev_toolchain.cmake" OPTIONAL)
elseif(DEFINED RMP_DEV_COMPILER)
  # A configure that must not use [dev] compiler -- a release, or
  # RMP_DEV_TOOLCHAIN=OFF -- landing on a build directory where it was applied.
  # The presets cannot do that any more: debug and release have folders of
  # their own (the guard at the top of this file). A directory configured by
  # hand still can: `cmake --preset debug`, then the same build/debug again
  # with -DPRODUCTION_BUILD=ON. The build type and PRODUCTION_BUILD are
  # overwritten. The COMPILER IS NOT: dev_toolchain.cmake wrote it with FORCE,
  # and skipping the include here does not take it back out of the cache.
  #
  # So the release would quietly use your [dev] compiler instead of the one CI
  # ships with -- and when the two disagree about LTO, as clang's -flto=thin
  # and GCC's -flto=auto do, the linker says "file format not recognized" with
  # nothing on screen to connect it to a configure ten minutes ago. That cost
  # an afternoon once, when the two presets shared one folder.
  #
  # Refusing is the honest answer: a release build you cannot trust to be the
  # release build is worth less than no release build at all.
  message(FATAL_ERROR
    "This build directory was configured with [dev] compiler "
    "(${RMP_DEV_COMPILER}, from rmp.toml), and the compiler "
    "stays in its cache. A release build must not inherit it, nor one with "
    "RMP_DEV_TOOLCHAIN=OFF: CI builds with the platform default.\n"
    "  A release has a folder of its own: `cmake --preset release` "
    "(build/release), or `rmp build release`. To reuse this folder for it, "
    "delete the folder first.")
endif()

# The oldest macOS the game opens on. Left unset, the toolchain writes the SDK's
# own version into every slice -- macOS 26 for a build on a macos-26 runner --
# and every Mac one release older refuses to open the game, with no message
# that says why. 10.15 is the floor std::filesystem (src/rmp/save/save.cpp) puts on
# Apple's libc++; the arm64 slice starts at 11.0 whatever this says, the first
# macOS on Apple silicon. Ignored on every other platform. The macos job reads
# it back out of the cache and checks every slice against it
# (tools/binary_check.py macos), so this is the one place the number lives.
# Before project(), which is where the toolchain reads it.
set(CMAKE_OSX_DEPLOYMENT_TARGET "10.15" CACHE STRING "Oldest macOS the game runs on")

set(BUILD_SHARED_LIBS OFF CACHE BOOL "Build Raylib as static libraries" FORCE)

set(CMAKE_EXPORT_COMPILE_COMMANDS ON CACHE BOOL "Generate compile_commands.json" FORCE)

project(${TEMPLATE_PROJECT_NAME})

# What this tree gave up to get built: every degradation says so through
# rmp_degraded(), which also writes it down for CI's warnings zip.
include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/degraded.cmake")

# A dependency's warnings are not shown unless they are errors (Omar,
# 2026-12-08). A vendored target compiles with -w (below, where raylib is
# added); what -w cannot reach is said at the link -- GCC's LTO re-optimising
# raylib's stb_image, zig building its own libc++ -- so every link goes
# through tools/build_noise.py, which prints all of a failed link and, of one
# that worked, all but the warnings whose every place is a dependency's; those
# go to rmp-hidden-warnings.log in the tree. -DRMP_QUIET_DEPENDENCIES=OFF
# shows everything. A machine with no Python (the BSD VMs) links as before.
option(RMP_QUIET_DEPENDENCIES "Hide dependencies' warnings at the link" ON)
if(RMP_QUIET_DEPENDENCIES AND TEMPLATE_PYTHON)
  foreach(_lang C CXX)
    if(NOT CMAKE_${_lang}_LINKER_LAUNCHER)
      set(CMAKE_${_lang}_LINKER_LAUNCHER "${TEMPLATE_PYTHON}"
          "${CMAKE_CURRENT_SOURCE_DIR}/tools/build_noise.py" link "${CMAKE_CURRENT_SOURCE_DIR}" --)
    endif()
  endforeach()
endif()

# The compilers this build uses, exactly, in every configure's output -- so a
# log, a CI job's included, always says which C and C++ compiler and which
# linker made what it reports on.
set(_rmp_c_version "${CMAKE_C_COMPILER_VERSION}")
if(_rmp_c_version STREQUAL "" AND CMAKE_C_COMPILER_ID STREQUAL "TinyCC")
  # CMake reads no version out of tcc: tcc says it itself.
  execute_process(COMMAND "${CMAKE_C_COMPILER}" -v OUTPUT_VARIABLE _rmp_c_version
                  OUTPUT_STRIP_TRAILING_WHITESPACE ERROR_QUIET)
endif()
message(STATUS "=== C compiler:   ${CMAKE_C_COMPILER} (${CMAKE_C_COMPILER_ID} ${_rmp_c_version})")
message(STATUS "=== C++ compiler: ${CMAKE_CXX_COMPILER} (${CMAKE_CXX_COMPILER_ID} ${CMAKE_CXX_COMPILER_VERSION})")
message(STATUS "=== Linker:       ${CMAKE_LINKER} (as the C++ compiler drives it; [dev] linker below picks another)")

# --- Windows has three toolchains, and CMake names two of them ---------------
# MSVC is cl and clang-cl. MINGW is GCC, or Clang, for the GNU ABI. The third
# is Clang's own driver -- clang and clang++, what LLVM's installer and Visual
# Studio's "C++ Clang tools" put on PATH, and what [dev] compiler = "clang"
# finds on Windows -- which builds for MSVC's ABI: it takes GCC's compile
# flags, links against Microsoft's C runtime, and hands the link to lld-link or
# link.exe, which take none of GNU ld's flags. CMake sets WIN32 for it and
# neither MSVC nor MINGW, so every `if(MSVC) ... else()` below took it for a
# GNU toolchain: -Wl,--gc-sections, -Wl,-s and -Wl,--dynamicbase went to
# lld-link, which ignores what it does not know with a warning ("ignoring
# unknown argument '--dynamicbase', did you mean '-dynamicbase'") -- so the
# release was not stripped of dead code, opened a console behind the game and
# needed the VC++ Redistributable -- and a game in C asked it for m.lib.
#
#   RMP_MSVC_ABI        the C runtime and the linker are Microsoft's
#   RMP_CLANG_MSVC_ABI  ...and the driver is Clang's GNU one, not cl's
#
# tests/configure_test.py configures this file for exactly that toolchain, on
# any machine with clang and lld-link, and reads the link line back.
set(RMP_MSVC_ABI OFF)
set(RMP_CLANG_MSVC_ABI OFF)
if(MSVC)
  set(RMP_MSVC_ABI ON)
elseif(WIN32 AND (CMAKE_CXX_SIMULATE_ID STREQUAL "MSVC" OR CMAKE_C_SIMULATE_ID STREQUAL "MSVC"))
  set(RMP_MSVC_ABI ON)
  set(RMP_CLANG_MSVC_ABI ON)
  message(STATUS "=== Windows: Clang's GNU driver for MSVC's ABI (Microsoft's runtime and linker flags) ===")
endif()

# Whether the linker TAKES a flag, which is not whether the link succeeds:
# lld-link and link.exe ignore an option they do not know and say so in a
# warning, and CMake's check_linker_flag() reads lld-link's wording of it as a
# yes. VAR is set in the cache, like check_linker_flag()'s, and asked afresh:
# a cached yes from another linker is how a flag that went away would hide.
include(CheckSourceCompiles)
function(rmp_linker_takes lang flags var)
  unset(${var} CACHE)
  set(CMAKE_REQUIRED_LINK_OPTIONS ${flags})
  set(CMAKE_REQUIRED_QUIET ON)
  check_source_compiles(${lang} "int main(void) { return 0; }" ${var}
    FAIL_REGEX "ignoring unknown argument" # lld-link
               "unrecognized option"       # link.exe, LNK4044
               "unknown option" "[Ww]arning: .*ignor")
endfunction()

# tcc as the C compiler ([dev] c_compiler): what it takes for its code to link
# and run with everyone else's. Nothing when the C compiler is not tcc.
include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/tcc.cmake")

# --- what the .exe asks of the player's machine ------------------------------
# Windows and nothing else: a player double-clicking the game has no compiler
# installed, so the C and C++ runtimes go INTO the .exe. After project(),
# because MSVC and MINGW are not set before it (above it, the static CRT is
# silently never applied). Before add_subdirectory(raylib), so raylib and GLFW,
# which inherit the variable, are built against the same runtime.
#
#   MSVC   /MT (/MTd in Debug): the CRT in the .exe, no VC++ Redistributable.
#          Clang's GNU driver for MSVC's ABI takes the same variable (CMake
#          turns it into --dependent-lib=libcmt): RMP_MSVC_ABI, not MSVC.
#          A Debug build clang sanitizes keeps /MT: LLVM's ASan has no
#          library for the debug runtime (cmake/sanitize.cmake).
#   MinGW  -static: libstdc++, libgcc and winpthread in the .exe, not
#          libstdc++-6.dll and libgcc_s_seh-1.dll next to a compiler the player
#          does not have.
#
# The Universal C Runtime is part of Windows 10 and stays a DLL. The windows
# jobs read every shipped .exe's imports (tools/binary_check.py windows) and
# boot it with MinGW off PATH, because a runner with MinGW on PATH starts an
# .exe that needs it.
#
# No /arch: the x64 baseline is SSE2, which every x64 CPU has. /arch:AVX2 would
# make the .exe die with an illegal instruction on a CPU without AVX2, and there
# is no such thing on ARM64.
if(RMP_MSVC_ABI)
  set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
  # fopen, getenv and their wide twins are the C library every other platform
  # has; the *_s versions Microsoft's runtime asks for instead are Annex K,
  # which no other runtime ships. clang -- either driver -- said so at every
  # call, 20 warnings in a Debug build of the demo; cl says it at /W3, which
  # this build does not ask of it. Omar, 2026-12-08.
  add_compile_definitions(_CRT_SECURE_NO_WARNINGS)
  # cl reads a source file in the machine's code page, and writes its string
  # literals in that code page too, unless /utf-8 says both are UTF-8: a
  # [window] title with an accent -- written in UTF-8 into
  # rmp/generated/config.h -- reached the .exe as other bytes, and a capital I
  # with an acute (UTF-8 C3 8D) as "?" on a Western code page, which has no
  # character at 0x8D. raylib and Windows read the title as UTF-8. Only cl: clang-cl and clang already read
  # and write UTF-8, and clang's own driver would take /utf-8 for a file. On
  # every target, raylib included, since it is added below. src/rmp/app/app.cpp
  # refuses to compile where a literal is not UTF-8. Omar, 2026-12-09.
  add_compile_options("$<$<COMPILE_LANG_AND_ID:C,MSVC>:/utf-8>"
                      "$<$<COMPILE_LANG_AND_ID:CXX,MSVC>:/utf-8>")
elseif(MINGW)
  add_link_options(-static)
endif()

# [dev] linker, and it has to be HERE rather than with the compiler above:
# choosing a linker means checking that it links, and checking that means
# compiling something, which needs project() to have run. See gen_dev_linker()
# in tools/configure.py for what the check is and why guessing was not enough.
#
# And [dev] sanitize, for the same reason: deciding whether a sanitizer can be
# had means building and running a program. cmake/sanitize.cmake says what a
# Debug build is checked with -- the hardening every Debug build gets, and the
# sanitizers -- and provides rmp_apply_debug_checks(), which
# rmp_apply_compile_flags() below calls for every Debug target.
if(NOT PRODUCTION_BUILD)
  include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/dev_linker.cmake" OPTIONAL)
  include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/dev_sanitize.cmake" OPTIONAL)
  include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/sanitize.cmake")
endif()

# --- raylib -----------------------------------------------------------------
# Which backend raylib is built against. Everything except these two cases is
# raylib's own default (Desktop on the desktops, Web under Emscripten, Android
# under the NDK), and none of that is worth restating here.
#
#   [windows] backend = "win32"  -> PLATFORM=Win32, raylib's native Win32
#                                   backend and no GLFW at all. That branch of
#                                   raylib's CMake is OURS: see the patch note
#                                   in thirdparty/FROZEN_VERSIONS.md.
#   linux-drm                    -> PLATFORM=DRM, straight to the screen with
#                                   no X11 and no Wayland.
if(RMP_TARGET_DRM)
  set(PLATFORM "DRM" CACHE STRING "" FORCE)
  message(STATUS "=== PLATFORM: DRM/KMS, no X11 and no Wayland ===")
elseif(WIN32 AND TEMPLATE_WINDOWS_BACKEND STREQUAL "win32")
  set(PLATFORM "Win32" CACHE STRING "" FORCE)
  message(STATUS "=== WINDOWS BACKEND: native Win32, no GLFW ===")
elseif(WIN32 AND TEMPLATE_WINDOWS_BACKEND STREQUAL "rgfw")
  set(PLATFORM "RGFW" CACHE STRING "" FORCE)
  message(STATUS "=== WINDOWS BACKEND: RGFW ===")
elseif(UNIX AND NOT APPLE AND NOT EMSCRIPTEN AND TEMPLATE_LINUX_BACKEND STREQUAL "rgfw")
  set(PLATFORM "RGFW" CACHE STRING "" FORCE)
  message(STATUS "=== LINUX BACKEND: RGFW ===")
endif()

# [web] backend. The web preset asks for PLATFORM=Web, which means "build for the
# browser"; this turns that into WHICH of raylib's three web backends does it.
#
# Emscripten compiles the code in all three cases — what changes is who raylib
# talks to. "glfw" calls GLFW, and Emscripten emulates GLFW in JavaScript
# (-sUSE_GLFW=3, below, is that shim). "emscripten" calls the browser through
# Emscripten's own API with nothing in between. "rgfw" brings RGFW instead.
if(EMSCRIPTEN AND PLATFORM STREQUAL "Web")
  if(TEMPLATE_WEB_BACKEND STREQUAL "emscripten")
    set(PLATFORM "WebEmscripten" CACHE STRING "" FORCE)
    message(STATUS "=== WEB BACKEND: Emscripten directly, no GLFW shim ===")
  elseif(TEMPLATE_WEB_BACKEND STREQUAL "rgfw")
    set(PLATFORM "WebRGFW" CACHE STRING "" FORCE)
    message(STATUS "=== WEB BACKEND: RGFW ===")
  else()
    message(STATUS "=== WEB BACKEND: GLFW, through Emscripten's shim ===")
  endif()
endif()

# [linux] protocol: X11, Wayland or both, each one looked for before GLFW is,
# and left out with a warning when this machine cannot build it
# (cmake/linux_protocols.cmake). NOT applied to DRM or RGFW: DRM talks to the
# kernel directly and has no compositor at all, and RGFW brings its own
# windowing.
if(UNIX AND NOT APPLE AND NOT EMSCRIPTEN AND NOT ANDROID
   AND NOT RMP_TARGET_DRM AND NOT PLATFORM STREQUAL "RGFW")
  include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/linux_protocols.cmake")
endif()

# What the vendored projects ask of CMake is older than what we ask: raylib
# 3.22, GLFW 3.16...3.28, raymob 3.22.1. A CMake that drops compatibility with
# those versions refuses their cmake_minimum_required() -- 4.0 did it to
# everything before 3.5 -- and the framework would stop configuring for a
# line in somebody else's file. From CMake 4.0 this variable raises every such
# call to it, so they are read at our own floor, the one CI builds with; an
# older CMake does not know it and changes nothing. A value given on the
# command line wins.
if(NOT DEFINED CMAKE_POLICY_VERSION_MINIMUM)
  set(CMAKE_POLICY_VERSION_MINIMUM 3.30)
endif()

add_subdirectory(thirdparty/raylib)

# [raylib] disabled_modules. raylib's own SUPPORT_* CMake options are not used:
# they only take effect with CUSTOMIZE_BUILD=ON, and turning that on flips
# roughly fifteen flags that are 0 in config.h to ON, because
# cmake/ParseConfigHeader.cmake maps any uncommented #define to ON without
# reading its value. Supplying the complete set with EXTERNAL_CONFIG_FLAGS is
# the only way to get what the config actually asked for.
include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/raylib_flags.cmake")
target_compile_definitions(raylib PRIVATE ${RAYLIB_CONFIG_DEFS})
if (NOT PRODUCTION_BUILD)
  add_subdirectory(thirdparty/raymob)
endif()

# Vendored code is not ours to fix, and its warnings drown out the ones that
# are. raylib builds clean on the compiler its authors use and noisily on the
# next one along: clang does not know GCC's -Wno-stringop-overflow and says so
# once per translation unit, and stb_vorbis.c has a pointer comparison that is
# tautological on every 64-bit target. Neither is a bug we can act on.
#
# So the whole raylib target is compiled quietly, for the same reason
# thirdparty/ is excluded from clang-format and clang-tidy: one rule, applied
# in three places, and the build log left holding only our own output.
#
# -Werror=... survives this. -w inhibits warnings, not errors, so raylib's own
# -Werror=pointer-arith and -Werror=implicit-function-declaration still stop
# the build if they ever fire. Silence is not the same as permission.
#
# Every target under thirdparty/, not raylib alone: GLFW is a target of its
# own inside raylib's tree, and so is whatever a vendored project adds next.
function(_rmp_quiet_vendored dir)
  get_property(_targets DIRECTORY "${dir}" PROPERTY BUILDSYSTEM_TARGETS)
  foreach(_target IN LISTS _targets)
    get_target_property(_type ${_target} TYPE)
    if(_type MATCHES "^(STATIC_LIBRARY|SHARED_LIBRARY|MODULE_LIBRARY|OBJECT_LIBRARY|EXECUTABLE)$")
      if(MSVC)
        target_compile_options(${_target} PRIVATE /w)
      else()
        target_compile_options(${_target} PRIVATE -w)
      endif()
    endif()
  endforeach()
  get_property(_dirs DIRECTORY "${dir}" PROPERTY SUBDIRECTORIES)
  foreach(_sub IN LISTS _dirs)
    _rmp_quiet_vendored("${_sub}")
  endforeach()
endfunction()
_rmp_quiet_vendored("${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raylib")
if(NOT PRODUCTION_BUILD)
  _rmp_quiet_vendored("${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raymob")
endif()

# --- what every target of ours is compiled with ------------------------------
# One function, applied to raylib, to the framework library and to every
# executable, so the release flags cannot drift between them. CMake's IPO is
# per target, and a target that links raylib's LTO archive without it hands
# LLVM bitcode to plain ld ("file format not recognized"); applying the same
# function everywhere is what keeps that from ever happening again.
set(RMP_IPO OFF)
# Whether this toolchain can do link-time optimisation at all. CMake's IPO
# property is enforced (CMP0069): set on a toolchain that cannot honour it --
# a gcc without its LTO plugin, a clang with no llvm-ar beside it -- it stops
# the configure. Asked once, here, so a release the toolchain cannot optimise
# across files is built without LTO, with a warning that says what it loses,
# instead of not built at all.
set(RMP_IPO_SUPPORTED ON)
if(PRODUCTION_BUILD AND NOT EMSCRIPTEN)
  include(CheckIPOSupported)
  check_ipo_supported(RESULT RMP_IPO_SUPPORTED OUTPUT _rmp_ipo_why LANGUAGES C CXX)
  if(NOT RMP_IPO_SUPPORTED)
    string(STRIP "${_rmp_ipo_why}" _rmp_ipo_why)
    rmp_degraded("link-time optimisation"
      "This toolchain cannot do link-time optimisation, so the release is built "
      "without it: the same game in a larger and somewhat slower binary, which the size "
      "budget may notice.
Why: ${_rmp_ipo_why}")
  endif()
endif()
function(rmp_apply_compile_flags target)
  if(PRODUCTION_BUILD)
    if(MSVC)
      target_compile_options(${target} PRIVATE /O2)
      if(RMP_IPO_SUPPORTED)
        target_compile_options(${target} PRIVATE /GL)
        set_property(TARGET ${target} PROPERTY INTERPROCEDURAL_OPTIMIZATION TRUE)
      endif()
    elseif(EMSCRIPTEN)
      # Emscripten/WebAssembly - skip LTO, use -Oz for size optimization
      target_compile_options(${target} PRIVATE -Oz)
    else() # Linux, macOS, MinGW
      target_compile_options(${target} PRIVATE -O3
        "$<$<COMPILE_LANGUAGE:C>:${RMP_RELEASE_C_FLAGS}>"
        "$<$<COMPILE_LANGUAGE:CXX>:${RMP_RELEASE_CXX_FLAGS}>")
      if(RMP_RELEASE_PIE_APPLIED)
        set_property(TARGET ${target} PROPERTY POSITION_INDEPENDENT_CODE ON)
      endif()
      if(RMP_IPO_SUPPORTED AND NOT CMAKE_SYSTEM_NAME STREQUAL "NetBSD")
        # NetBSD's linker does not process the GCC LTO bytecode stored in static
        # archives, leaving raylib symbols (TraceLog, LoadImage, ...) undefined
        # at link time. Skip LTO there; keep it everywhere else.
        set_property(TARGET ${target} PROPERTY INTERPROCEDURAL_OPTIMIZATION TRUE)
      endif()
    endif()
  else()
    if(MSVC)
      target_compile_options(${target} PRIVATE /Od /Zi)
    else()
      target_compile_options(${target} PRIVATE -O0)
    endif()
    rmp_apply_debug_checks(${target})
  endif()
  # Dead-code stripping needs every function in its own section; the linker
  # half is in rmp_apply_link_flags. Not on MSVC (/OPT:REF does not need it)
  # and not on Emscripten (wasm-ld gc-sections is on by default).
  if(NOT MSVC AND NOT EMSCRIPTEN)
    target_compile_options(${target} PRIVATE -ffunction-sections -fdata-sections)
  endif()
endfunction()

if(PRODUCTION_BUILD)
  if(MSVC)
    set(RMP_IPO ${RMP_IPO_SUPPORTED})
    message("===INITIALIZING PRODUCTION BUILD WITH MSVC===")
  elseif(EMSCRIPTEN)
    message("===INITIALIZING PRODUCTION BUILD WITH EMSCRIPTEN===")
  elseif(CMAKE_SYSTEM_NAME STREQUAL "NetBSD")
    message("===INITIALIZING PRODUCTION BUILD WITH GCC OR CLANG (NetBSD: LTO disabled)===")
  else()
    set(RMP_IPO ${RMP_IPO_SUPPORTED})
    message("===INITIALIZING PRODUCTION BUILD WITH GCC OR CLANG===")
  endif()
else()
  if(MSVC)
    message("===INITIALIZING DEBUGGING WITH MSVC===")
  else()
    message("===INITIALIZING DEBUGGING WITH GCC OR CLANG===")
  endif()
endif()

# Ship the binary without its debug symbols.
#
# Nothing in the release path was taking them out, and under zig cc that is
# not a rounding error. The Linux x64 binary was 4,613,528 bytes, of which
# 3.7 MB was DWARF -- most of it for zig's own bundled libc and compiler-rt,
# code the game never steps through. Stripped it is 913,128, and after
# `upx --best` 301,848, against 303,620 for the same game built by the host's
# gcc. Targeting glibc 2.28 costs 41 KB uncompressed and less than nothing
# compressed; the megabyte was symbols no one was ever going to read.
#
# -Wl,-s rather than a POST_BUILD ${CMAKE_STRIP}, because most of these
# builds are cross-compiles and GNU strip is target-specific: the image's
# x86-64 /usr/bin/strip cannot touch the arm64 or riscv64 output, whereas the
# linker that produced the file is by definition the right tool for it.
#
# Not MSVC's ABI, whatever the driver: its debug info is in a separate .pdb,
# and neither of its linkers has a -s. Not Emscripten: at
# -Oz the wasm carries no DWARF and wasm-ld reads -s as something else. Not
# Android: gradle strips the .so itself, and wants the unstripped one first so
# it can upload the symbols to Play for the crash reports.
#
# Checked rather than assumed, for the reason cmake/generated/dev_linker.cmake
# exists: this has to hold on 17 targets, four of which are BSD linkers
# twenty minutes away, and ld64 dropped plain -s years ago (-S and -x are the
# spellings Apple kept). A linker that will not take it simply does not strip.
set(RMP_STRIP_FLAGS "")
if(PRODUCTION_BUILD AND NOT RMP_MSVC_ABI AND NOT EMSCRIPTEN AND NOT ANDROID)
  if(APPLE)
    set(_rmp_strip "-Wl,-S" "-Wl,-x")
  else()
    set(_rmp_strip "-Wl,-s")
  endif()
  rmp_linker_takes(CXX "${_rmp_strip}" RMP_LINKER_CAN_STRIP)
  if(RMP_LINKER_CAN_STRIP)
    set(RMP_STRIP_FLAGS ${_rmp_strip})
    message(STATUS "=== RELEASE: stripping symbols at link (${RMP_STRIP_FLAGS}) ===")
  else()
    message(STATUS "=== RELEASE: linker will not strip, shipping symbols ===")
  endif()
endif()

# --- release hardening --------------------------------------------------------
# What the binary a player runs is compiled and linked with, so that a memory
# bug in it is harder to turn into anything worse. Release builds only -- Debug
# has the sanitizers instead, cmake/sanitize.cmake -- and every flag was
# MEASURED before it went in, because a release is kept as small as it can be:
# one costing more than 3% of the stripped binary is not here -- PIE aside, by
# Omar's decision, below. Measured cost on
# linux-x64-glibc as CI builds it (tools/linux_build.sh: zig cc, LTO, stripped;
# 1 149 120 bytes before any of them, 352 524 after upx --best --lzma):
#
#   -D_FORTIFY_SOURCE=3            +3.6 KB  (+0.32%)  glibc only, see below
#   -fstack-protector-strong      +20.2 KB  (+1.80%)
#   -fstack-clash-protection       +0.3 KB  (+0.03%)
#   -Wl,-z,relro -Wl,-z,now          +0 KB  zig's lld writes both already
#   -Wl,-z,noexecstack               +0 KB  zig's lld writes it already
#   _LIBCPP_HARDENING_MODE=FAST    +2.9 KB  (+0.25%)  zig's C++ library is libc++
#   all of the above together     +22.7 KB  (+2.03%)  1 172 400 bytes, 357 056 packed
#
#   -pie                          +61.9 KB  (+5.52%)  ADOPTED over the 3% rule, by
#       Omar's decision of 2026-10-10: without it the executable sits at the
#       same address on every run, and ASLR moves everything but the code an
#       exploit most wants to find. 58.5 KB of it is .rela.dyn, one relocation
#       per pointer the loader has to fix; their packed form (DT_RELR, -z
#       pack-relative-relocs) needs glibc 2.36, and [linux] glibc is 2.28, so
#       that is the price until the floor moves. RMP_RELEASE_PIE=OFF, to measure.
#
# linux-x64-musl (zig, dynamic): +19.4 KB (+1.72%) together, the same flags
# within 0.1% each, FORTIFY aside. The gcc-built targets (riscv64, the DRM
# pair) get them from Ubuntu's gcc already, which defaults to every one of
# these but the C++ checks: +0 bytes each, and _GLIBCXX_ASSERTIONS +8.0 KB
# (+0.72%) on gcc 13.
# _FORTIFY_SOURCE only where the C library is glibc: musl ignores it, and the
# BSDs' libcs have their own and are not measured here. Level 3 where the
# compiler has __builtin_dynamic_object_size, 2 otherwise; -U first, because
# Ubuntu's gcc defines it already and a second -D would be a warning.
#
# The other platforms, said rather than assumed:
#   macOS    -fstack-protector-strong and the libc++ check (the measurement
#            above, made with the same clang; there is no Mac here). PIE and a
#            non-executable stack are the platform's own and always on.
#   Windows  MSVC: /GS, /DYNAMICBASE, /NXCOMPAT and /HIGHENTROPYVA are its
#            defaults, and /guard:cf is not here -- it could not be measured.
#            Clang for MSVC's ABI links with the same two linkers, so the
#            three link defaults are its own too, and nothing is asked for.
#            MinGW: --dynamicbase, --nxcompat and --high-entropy-va are
#            binutils' defaults since 2.36, asked for anyway where the linker
#            takes them; -fstack-protector-strong is not, because on MinGW it
#            can mean shipping libssp-0.dll and nothing here could check that.
#   Web      a wasm module has no executable stack and no loader to randomise.
#   Android  the NDK compiles with -fstack-protector-strong and
#            -D_FORTIFY_SOURCE=2 by itself ($ANDROID_NDK/build/cmake/flags.cmake), and
#            Android has required PIE since 5.0. raymob's CMakeLists builds it.
#   iOS      PIE and the stack protector are Xcode's defaults.
#
# Checked, every one, like the strip above: a flag a toolchain does not take is
# left out and said, never a broken build. What the linker made of them is read
# off the shipped binary by `tools/binary_check.py elf` in the Linux jobs.
# BEGIN flags documented on rmp-docs framework/security.html
set(RMP_RELEASE_C_FLAGS "")
set(RMP_RELEASE_CXX_FLAGS "")
set(RMP_RELEASE_LINK_FLAGS "")
set(RMP_RELEASE_PIE_APPLIED OFF)
option(RMP_RELEASE_PIE "Link a Linux or BSD release position-independent (+5.5% on linux-x64-glibc)" ON)
if(PRODUCTION_BUILD AND NOT RMP_MSVC_ABI AND NOT EMSCRIPTEN AND NOT ANDROID AND NOT IOS)
  include(CheckCCompilerFlag)
  include(CheckCSourceCompiles)
  set(CMAKE_REQUIRED_QUIET ON)
  set(_said "")
  # What a flag this toolchain refuses takes away from the release, said in a
  # WARNING after the checks (Omar, 2026-12-08): the build goes on without it,
  # and whoever reads the log knows what the binary does not have.
  set(_omitted "")
  macro(_rmp_release_lost flag loss)
    list(APPEND _omitted "  ${flag}: ${loss}")
  endmacro()
  # Each check answers afresh: a cached yes from another compiler is how a flag
  # that went away would hide.
  macro(_rmp_release_check kind flag var)
    unset(${var} CACHE)
    if("${kind}" STREQUAL "compile")
      check_c_compiler_flag("${flag}" ${var})
    else()
      rmp_linker_takes(C "${flag}" ${var})
    endif()
  endmacro()

  if(NOT WIN32)
    _rmp_release_check(compile -fstack-protector-strong RMP_HAS_SSP_STRONG)
    if(RMP_HAS_SSP_STRONG)
      list(APPEND RMP_RELEASE_C_FLAGS -fstack-protector-strong)
      list(APPEND _said stack-protector-strong)
    else()
      _rmp_release_lost(-fstack-protector-strong
        "a buffer overrun on the stack is not caught before the function returns through it")
    endif()
    # Bounds checks in the C++ library: libstdc++'s and libc++'s cheap ones.
    # Each is a define the other library ignores. zig c++ already defines
    # _LIBCPP_HARDENING_MODE on its own command line, ahead of ours, so ours
    # redefined it -- the same value in the end, and a -Wmacro-redefined in
    # each of the 62 files of the Linux release. -U first: one definition.
    list(APPEND RMP_RELEASE_CXX_FLAGS -D_GLIBCXX_ASSERTIONS -U_LIBCPP_HARDENING_MODE
         -D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_FAST)
    list(APPEND _said "C++ library bounds checks")
  endif()

  if(WIN32)
    foreach(_flag -Wl,--dynamicbase -Wl,--nxcompat -Wl,--high-entropy-va)
      string(MAKE_C_IDENTIFIER "RMP_LD_TAKES${_flag}" _var)
      _rmp_release_check(link ${_flag} ${_var})
      if(${_var})
        list(APPEND RMP_RELEASE_LINK_FLAGS ${_flag})
        list(APPEND _said ${_flag})
      elseif(_flag STREQUAL "-Wl,--dynamicbase")
        _rmp_release_lost(${_flag} "the .exe loads at the same address every time (no ASLR for it)")
      elseif(_flag STREQUAL "-Wl,--nxcompat")
        _rmp_release_lost(${_flag} "Windows may run data as code (no DEP for the .exe)")
      else()
        _rmp_release_lost(${_flag} "the address randomisation of a 64-bit .exe has less room to move")
      endif()
    endforeach()
  elseif(NOT APPLE)
    unset(RMP_LIBC_IS_GLIBC CACHE)
    check_c_source_compiles("#include <features.h>
      #if !defined(__GLIBC__)
      #error not glibc
      #endif
      int main(void) { return 0; }" RMP_LIBC_IS_GLIBC)
    if(RMP_LIBC_IS_GLIBC)
      unset(RMP_HAS_DYNAMIC_OBJECT_SIZE CACHE)
      check_c_source_compiles("#if !defined(__has_builtin)
      #error no __has_builtin
      #elif !__has_builtin(__builtin_dynamic_object_size)
      #error no __builtin_dynamic_object_size
      #endif
      int main(void) { return 0; }" RMP_HAS_DYNAMIC_OBJECT_SIZE)
      if(RMP_HAS_DYNAMIC_OBJECT_SIZE)
        set(_level 3)
      else()
        set(_level 2)
      endif()
      list(APPEND RMP_RELEASE_C_FLAGS -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=${_level})
      list(APPEND _said FORTIFY_SOURCE=${_level})
    endif()
    _rmp_release_check(compile -fstack-clash-protection RMP_HAS_STACK_CLASH)
    if(RMP_HAS_STACK_CLASH)
      list(APPEND RMP_RELEASE_C_FLAGS -fstack-clash-protection)
      list(APPEND _said stack-clash-protection)
    else()
      _rmp_release_lost(-fstack-clash-protection
        "a large stack allocation can step over the guard page into other memory")
    endif()
    foreach(_flag -Wl,-z,relro -Wl,-z,now -Wl,-z,noexecstack)
      string(MAKE_C_IDENTIFIER "RMP_LD_TAKES${_flag}" _var)
      _rmp_release_check(link ${_flag} ${_var})
      if(${_var})
        list(APPEND RMP_RELEASE_LINK_FLAGS ${_flag})
        list(APPEND _said ${_flag})
      elseif(_flag STREQUAL "-Wl,-z,relro")
        _rmp_release_lost(${_flag} "the relocations stay writable, so an overwrite can redirect a library call")
      elseif(_flag STREQUAL "-Wl,-z,now")
        _rmp_release_lost(${_flag} "symbols bind lazily and the table of library addresses stays writable after start")
      else()
        _rmp_release_lost(${_flag} "the stack may be executable")
      endif()
    endforeach()
    if(RMP_RELEASE_PIE)
      include(CheckPIESupported)
      check_pie_supported(OUTPUT_VARIABLE _pie_why LANGUAGES C CXX)
      if(CMAKE_C_LINK_PIE_SUPPORTED AND CMAKE_CXX_LINK_PIE_SUPPORTED)
        set(RMP_RELEASE_PIE_APPLIED ON)
        list(APPEND _said pie)
      else()
        rmp_degraded("PIE" "RMP_RELEASE_PIE is on and this toolchain cannot link a PIE: ${_pie_why}")
      endif()
    endif()
  endif()
  # The C flags are the C++ flags too.
  list(PREPEND RMP_RELEASE_CXX_FLAGS ${RMP_RELEASE_C_FLAGS})
  unset(CMAKE_REQUIRED_QUIET)
  list(JOIN _said ", " _said)
  message(STATUS "=== RELEASE HARDENING: ${_said} ===")
  if(_omitted)
    list(JOIN _omitted "\n" _omitted)
    rmp_degraded("hardening"
      "This toolchain does not take every release hardening flag, so the release "
      "is built without these -- the game is the same, and this is what it does not have:\n"
      "${_omitted}\nA newer compiler or linker puts them back.")
  endif()
endif()
# END flags documented on rmp-docs framework/security.html

function(rmp_apply_link_flags target)
  # Dead-code stripping, the linker half.
  if(MSVC)
    target_link_options(${target} PRIVATE /OPT:REF /OPT:ICF)
  elseif(RMP_CLANG_MSVC_ABI)
    # The same two, through Clang's driver: LINKER: is CMake's spelling of
    # -Xlinker, and survives the de-duplication a bare -Xlinker would not.
    target_link_options(${target} PRIVATE "LINKER:/OPT:REF" "LINKER:/OPT:ICF")
  elseif(EMSCRIPTEN)
    # wasm-ld has its own --gc-sections and it is enabled by default
  elseif(APPLE)
    target_link_options(${target} PRIVATE -Wl,-dead_strip)
  else()
    # Not when tcc drives the link, as it does a game written in C whose C
    # compiler is tcc ([dev] c_compiler): tcc's own -Wl parser refuses
    # --gc-sections. That is a Debug build, where a few unused KB do not matter.
    target_link_options(${target} PRIVATE
      $<$<NOT:$<AND:$<LINK_LANGUAGE:C>,$<C_COMPILER_ID:TinyCC>>>:-Wl,--gc-sections>)
  endif()
  if(PRODUCTION_BUILD)
    if(MSVC)
      # There is no console to quit on Windows either
      set_target_properties(${target} PROPERTIES
              LINK_FLAGS "/SUBSYSTEM:WINDOWS /ENTRY:mainCRTStartup")
    elseif(RMP_CLANG_MSVC_ABI)
      # WIN32_EXECUTABLE is how CMake says /SUBSYSTEM:WINDOWS through this
      # driver, in place of the /subsystem:console it writes otherwise; the
      # entry point stays main().
      set_target_properties(${target} PROPERTIES WIN32_EXECUTABLE ON)
      target_link_options(${target} PRIVATE "LINKER:/ENTRY:mainCRTStartup")
    elseif(MINGW)
      target_link_options(${target} PRIVATE -mwindows)
    endif()
    if(RMP_STRIP_FLAGS)
      target_link_options(${target} PRIVATE ${RMP_STRIP_FLAGS})
    endif()
    if(RMP_RELEASE_LINK_FLAGS)
      target_link_options(${target} PRIVATE ${RMP_RELEASE_LINK_FLAGS})
    endif()
  endif()
endfunction()

rmp_apply_compile_flags(raylib)
# raylib's headers are not ours either: a consumer reaches them as SYSTEM, so
# -Wall -Wextra below speaks about our code and not about raylib.h's.
set_property(TARGET raylib PROPERTY SYSTEM TRUE)

# --- raylib's renderer optimized, in the headless Debug build of the examples --
# tools/examples_build.sh, and nothing else, turns this on, in
# build/examples-check: the three files of raylib a software-rendered frame
# spends its time in -- rcore.c, which carries rlgl and rlsw, the rasteriser,
# and rshapes.c and rtext.c, which draw through it -- at -O2
# -ffp-contract=off, still under the sanitizers rmp_apply_debug_checks() gave
# them. Everything of ours is -O0 like every Debug build, and so is the rest of
# raylib: rtextures.c, rmodels.c and raudio.c are the file loaders (stb_image,
# cgltf, miniaudio...), where a malformed file finds a memory bug, and -O2
# drops a load whose value nothing uses -- ASan cannot see a load that is not
# there. UBSan's checks go in before any optimisation and stay.
#
# Measured in the pinned image on four processors (2026-10-11): an e2e frame is
# about five times faster -- Pong's script 85 s at -O0, 17 s this way; the
# platformer's hit its 600 s ceiling at -O0 on a loaded machine and took 527 s
# on the runner -- and raylib compiles in 24 s instead of 17 s. All of raylib
# at -O2 played no faster and took 67 s to compile: rmodels.c alone was 73 s
# of processor time under ASan.
#
# -ffp-contract=off is what keeps the pixels: at -O2 a compiler may fuse a
# multiply and an add into one FMA instruction, rounded once instead of twice
# -- GCC on arm64 and riscv64 would, where -O0 never does -- and an e2e shot is
# compared byte for byte. It was adopted only after all 72 e2e shots came out
# identical to their goldens in the pinned image, the same 72 hashes the -O0
# build draws, and the render check's frame hashed to its golden built this
# way too. The render check itself (tools/render_check.sh, build/memory, on
# every platform including the BSDs and Apple silicon), the coverage build
# and the sanitizer runs do NOT ask for it: they draw a handful of frames, and
# the golden hash stays drawn at -O0 everywhere it is compared.
option(RMP_RAYLIB_OPTIMIZED "Compile raylib's renderer at -O2 -ffp-contract=off in a PLATFORM=Memory Debug build (tools/examples_build.sh)" OFF)
set(RMP_RAYLIB_OPTIMIZED_SOURCES rcore.c rshapes.c rtext.c)
if(RMP_RAYLIB_OPTIMIZED)
  if(PRODUCTION_BUILD OR NOT PLATFORM STREQUAL "Memory")
    message(FATAL_ERROR "RMP_RAYLIB_OPTIMIZED is for the headless Debug build of the examples, "
      "which tools/examples_build.sh configures: PLATFORM Memory and not a production build. "
      "This one is PLATFORM ${PLATFORM}, PRODUCTION_BUILD ${PRODUCTION_BUILD}.")
  endif()
  if(MSVC)
    # Nothing has compared MSVC's pixels: raylib stays at /Od there, and says so.
    message(STATUS "=== RAYLIB: /Od, RMP_RAYLIB_OPTIMIZED is measured for GCC and Clang only ===")
  else()
    foreach(_source ${RMP_RAYLIB_OPTIMIZED_SOURCES})
      set(_path "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raylib/src/${_source}")
      if(NOT EXISTS "${_path}")
        message(FATAL_ERROR "RMP_RAYLIB_OPTIMIZED: ${_path} is gone; raylib's renderer moved, "
          "and RMP_RAYLIB_OPTIMIZED_SOURCES has to follow it")
      endif()
      # After the target's own -O0, so it is the one that counts.
      set_source_files_properties("${_path}" TARGET_DIRECTORY raylib
        PROPERTIES COMPILE_OPTIONS "-O2;-ffp-contract=off")
    endforeach()
    list(JOIN RMP_RAYLIB_OPTIMIZED_SOURCES ", " _said)
    message(STATUS "=== RAYLIB: ${_said} at -O2 -ffp-contract=off, still sanitized; "
      "the rest of raylib and our code -O0 ===")
  endif()
endif()

# --- warnings, on our code only ---------------------------------------------
# Every target built from OUR sources -- the framework, the game, every
# example, the tests, the packer -- and never raylib or thirdparty/, which stay
# quiet for the reasons above. Our code used to compile with no warning flag at
# all; -Wshadow reached it only through clang-tidy.
#
#   -Wno-missing-field-initializers  `{ .width = 8 }` leaves the other fields
#       at their defaults ON PURPOSE: it is how every options struct of the API
#       is written, and clang warns on each one.
#
# RMP_WERROR turns them into errors. The framework's unit stage and the CI
# lint job pass it, and so does tools/sanitize_check.sh, whose gcc is the
# second compiler; a game is never made to, because a newer compiler on its
# author's machine must not stop a build that was fine yesterday. MSVC keeps
# its default level: /W4 has not been measured on this code.
option(RMP_WERROR "Make a compiler warning in our own code an error" OFF)

# Lifetimes (Omar, 2026-12-12): every warning this compiler has about a
# pointer, a reference or a view that outlives what it points at, each asked
# for only once the compiler is seen to take it, so no other compiler is left
# out. Clang's -Wdangling family and -Wreturn-stack-address, gcc's
# -Wdangling-pointer, -Wdangling-reference and -Wreturn-local-addr.
#
# And Clang's flow-sensitive lifetime analysis, experimental and the best of
# them: it follows a pointer through assignments and scopes, which -Wdangling
# does not. Clang 22 is the first to have it; an older Clang is not asked at
# all, and a newer one is asked only after a probe shows the analysis catching
# a pointer to a local that has gone out of scope -- a probe proves only what
# it exercises. Like every warning here, an error under RMP_WERROR.
set(RMP_LIFETIME_FLAGS "")
if(NOT MSVC)
  include(CheckCXXCompilerFlag)
  foreach(_flag -Wdangling -Wdangling-gsl -Wdangling-field -Wdangling-initializer-list
                -Wdangling-assignment -Wdangling-assignment-gsl -Wdangling-capture
                -Wreturn-stack-address -Wdangling-pointer=2 -Wdangling-reference
                -Wreturn-local-addr)
    string(MAKE_C_IDENTIFIER "RMP_HAS${_flag}" _known)
    check_cxx_compiler_flag("${_flag}" ${_known})
    if(${_known})
      list(APPEND RMP_LIFETIME_FLAGS "${_flag}")
    endif()
  endforeach()
  set(_rmp_safety -Xclang -fexperimental-lifetime-safety -Wexperimental-lifetime-safety)
  if(CMAKE_CXX_COMPILER_ID STREQUAL "Clang" AND CMAKE_CXX_COMPILER_VERSION VERSION_GREATER_EQUAL 22)
    include(CheckCXXSourceCompiles)
    set(CMAKE_REQUIRED_QUIET ON)
    set(CMAKE_REQUIRED_FLAGS "${_rmp_safety};-Werror")
    list(JOIN CMAKE_REQUIRED_FLAGS " " CMAKE_REQUIRED_FLAGS)
    check_cxx_source_compiles("int main() { return 0; }" RMP_LIFETIME_SAFETY_TAKEN)
    check_cxx_source_compiles(
      "int main() { int *p = nullptr; { int local = 3; p = &local; } return *p; }"
      RMP_LIFETIME_SAFETY_MISSES)
    unset(CMAKE_REQUIRED_FLAGS)
    unset(CMAKE_REQUIRED_QUIET)
    if(RMP_LIFETIME_SAFETY_TAKEN AND NOT RMP_LIFETIME_SAFETY_MISSES)
      list(APPEND RMP_LIFETIME_FLAGS ${_rmp_safety})
      message(STATUS "=== LIFETIMES: Clang's lifetime safety analysis is on ===")
    else()
      message(STATUS "=== LIFETIMES: Clang ${CMAKE_CXX_COMPILER_VERSION} has no lifetime "
        "safety analysis that catches the probe's dangling pointer; -Wdangling and the rest only ===")
    endif()
  endif()
  list(JOIN RMP_LIFETIME_FLAGS " " _said)
  message(STATUS "=== LIFETIMES: ${_said} ===")
endif()

function(rmp_apply_warnings target)
  if(MSVC)
    return()
  endif()
  target_compile_options(${target} PRIVATE -Wall -Wextra -Wno-missing-field-initializers)
  if(RMP_LIFETIME_FLAGS)
    target_compile_options(${target} PRIVATE "$<$<COMPILE_LANGUAGE:CXX>:${RMP_LIFETIME_FLAGS}>")
  endif()
  if(RMP_WERROR)
    target_compile_options(${target} PRIVATE -Werror)
  endif()
endfunction()

# --- coverage ----------------------------------------------------------------
# tools/coverage_check.sh, and nothing else, turns this on, in build/coverage:
# clang's source-based coverage over the framework and the tests that run it
# -- not raylib or thirdparty/, which are not ours to cover, and not a game.
# The tests link librmp.a WHOLE (rmp_link_framework below): an archive gives
# the linker only the members something references, so a file no test reaches
# would be missing from the report instead of standing in it at 0%.
option(RMP_COVERAGE "Instrument the framework and its tests for coverage (tools/coverage_check.sh)" OFF)
if(RMP_COVERAGE AND (PRODUCTION_BUILD OR NOT CMAKE_CXX_COMPILER_ID MATCHES "Clang"))
  message(FATAL_ERROR "RMP_COVERAGE is clang's source-based coverage, of a Debug build, and "
                      "this is ${CMAKE_CXX_COMPILER_ID} (PRODUCTION_BUILD ${PRODUCTION_BUILD}). "
                      "Run it through tools/coverage_check.sh.")
endif()
function(rmp_apply_coverage target)
  if(RMP_COVERAGE)
    target_compile_options(${target} PRIVATE -fprofile-instr-generate -fcoverage-mapping)
    target_link_options(${target} PRIVATE -fprofile-instr-generate)
  endif()
endfunction()
# How a test executable links the framework: whole under RMP_COVERAGE.
function(rmp_link_framework target)
  if(RMP_COVERAGE)
    target_link_libraries(${target} PRIVATE "$<LINK_LIBRARY:WHOLE_ARCHIVE,rmp>")
  else()
    target_link_libraries(${target} PRIVATE rmp)
  endif()
  rmp_apply_coverage(${target})
endfunction()

# --- RESOURCES_PATH ----------------------------------------------------------
# Where the game reads its loose files from. Production: relative to the
# executable, ship resources/ next to it. Development: an absolute path, so the
# game loads its assets no matter which working directory it is launched from.
if(PRODUCTION_BUILD)
  set(RESOURCES_PATH "./resources/")
else()
  set(RESOURCES_PATH "${CMAKE_CURRENT_SOURCE_DIR}/resources/")
endif()

# Password the packer encrypts with. Obfuscation only (the password ends up in
# the binary). It is [resources] rres_password and nothing else: the runtime
# reads the same value from the generated rmp/config.h (RMP_RRES_PASSWORD) on
# every platform. A -D override here once reached the desktop build alone, so
# Android and iOS could no longer open the pack they shipped with.
set(RRES_PACK_PASSWORD "${TEMPLATE_RRES_PASSWORD}")

# --- the framework: one library ---------------------------------------------
# Everything under src/rmp/ except app.cpp, compiled ONCE and linked into the
# game, into every example and into the test binaries. Before this there was
# one executable that globbed all of src/ -- the user's game and the framework
# indistinguishable to CMake -- and unit_test re-listed seventeen framework
# sources by hand right under a comment explaining why globbing is safer.
#
# app.cpp stays OUT, and it is the entry point's other half: it references the
# symbol RMP_ENTRY_POINT emits (so that "no entry point" is a link error with a
# name), so it can only live in a translation unit that has one. rmp_add_game()
# compiles it into each executable, with that executable's own RESOURCES_PATH.
#
# The include directories are PUBLIC here and nowhere else in this file: every
# consumer inherits the same list, so a vendored header on this list is on the
# path of every CMake-built target at once. (Android and iOS have their own
# lists -- see the five-path note in CLAUDE.md -- and tests/configure_test.py
# checks all of them agree.)
file(GLOB_RECURSE RMP_SOURCES CONFIGURE_DEPENDS
  "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/*.cpp"
  "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/*.c"
)
list(REMOVE_ITEM RMP_SOURCES "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/app/app.cpp")

# RAYLIB_STUB_SOURCES is empty unless a module was disabled that rres still
# references. It lives in cmake/generated/, never in src/, which is the user's.
#
# NO src/rmp/ AT ALL is a game written in plain C -- examples/plain_c, whose
# recipe deletes it -- and then there is no framework to build. It used to stop
# here with "No SOURCES given to target: rmp", on the documented path.
if(RMP_SOURCES)
add_library(rmp STATIC ${RMP_SOURCES} ${RAYLIB_STUB_SOURCES})
set_property(TARGET rmp PROPERTY CXX_STANDARD 20)
target_include_directories(rmp PUBLIC
  "${CMAKE_CURRENT_SOURCE_DIR}/include/"
  "${CMAKE_CURRENT_SOURCE_DIR}/tests"
)
# SYSTEM, so the warnings of a vendored header are not reported in every file
# of ours that includes it: with these as plain -I, gcc printed 1293 of them.
target_include_directories(rmp SYSTEM PUBLIC
  "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/rres"
  "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/cute_aseprite"
  "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/cute_tiled"
  "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raymob"
  "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/clay"
  "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/cJSON"
  "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty"
)
# The library's RMP_RESOURCES_PATH is the game's, and it is only a DEFAULT: the
# entry point in each executable overrides it at run time, because an example
# with its own resources/ must not read the game's. See resources_root() in
# src/rmp/internal.h. PRIVATE, so it cannot collide with the executable's.
#
# The CMake variables keep their names (RESOURCES_PATH, PRODUCTION_BUILD): they
# live in CMake's cache and never reach the preprocessor. What the C++ sees is
# ours, and ours is RMP_.
target_compile_definitions(rmp PRIVATE RMP_RESOURCES_PATH="${RESOURCES_PATH}")
# What src/rmp/app/console.cpp asks: whether raylib changes the terminal the game
# is started from, which only its DRM backend does.
if(RMP_TARGET_DRM)
  target_compile_definitions(rmp PRIVATE RMP_TARGET_DRM=1)
endif()
if(PRODUCTION_BUILD)
  target_compile_definitions(rmp PUBLIC RMP_PRODUCTION_BUILD=1)
else()
  target_compile_definitions(rmp PUBLIC RMP_PRODUCTION_BUILD=0)
endif()
target_link_libraries(rmp PUBLIC raylib_static)
# rmp_yarnc: the framework's Yarn compiler, built for the machine that builds,
# to compile a game's .yarn into it at build time ([dialogue] build). Only
# where that machine is the target too: a cross build compiles at runtime.
if(NOT CMAKE_CROSSCOMPILING AND NOT EMSCRIPTEN AND NOT ANDROID AND NOT IOS)
  file(GLOB _yarnc_sources CONFIGURE_DEPENDS
       "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/dialogue/yarn_parse.cpp"
       "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/dialogue/yarn_compile.cpp"
       "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/dialogue/yarn_value.cpp"
       "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/dialogue/yarn_bytes.cpp")
  add_executable(rmp_yarnc "${CMAKE_CURRENT_SOURCE_DIR}/tools/rmp_yarnc.cpp" ${_yarnc_sources})
  set_property(TARGET rmp_yarnc PROPERTY CXX_STANDARD 20)
  set_property(TARGET rmp_yarnc PROPERTY EXCLUDE_FROM_ALL TRUE)
  target_include_directories(rmp_yarnc PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/include")
  target_include_directories(rmp_yarnc SYSTEM PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raylib/src" "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty")
  rmp_apply_compile_flags(rmp_yarnc)
  rmp_apply_link_flags(rmp_yarnc)
  rmp_apply_warnings(rmp_yarnc)
endif()

# A game's .yarn scripts compiled into it, when [dialogue] build says so:
# "embedded", or "auto" in a release. The generated file is the table
# rmp::assets::load_dialogue() looks in before resources/.
function(rmp_embed_dialogue NAME RES_DIR)
  set(_mode "${TEMPLATE_DIALOGUE_BUILD}")
  if(_mode STREQUAL "auto")
    if(PRODUCTION_BUILD)
      set(_mode "embedded")
    else()
      set(_mode "runtime")
    endif()
  endif()
  if(NOT _mode STREQUAL "embedded" OR NOT TARGET rmp_yarnc)
    return()
  endif()
  file(GLOB_RECURSE _yarn RELATIVE "${RES_DIR}" CONFIGURE_DEPENDS "${RES_DIR}/*.yarn")
  if(NOT _yarn)
    return()
  endif()
  set(_scripts "")
  foreach(_f IN LISTS _yarn)
    list(APPEND _scripts "${RES_DIR}/${_f}")
  endforeach()
  set(_out "${CMAKE_CURRENT_BINARY_DIR}/generated/${NAME}_dialogue.cpp")
  add_custom_command(OUTPUT "${_out}"
    COMMAND rmp_yarnc "${_out}" "${RES_DIR}" ${_yarn}
    DEPENDS rmp_yarnc ${_scripts}
    COMMENT "rmp_yarnc: compiling ${NAME}'s dialogue into it"
    VERBATIM)
  target_sources(${NAME} PRIVATE "${_out}")
  target_include_directories(${NAME} PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp")
  target_compile_definitions(${NAME} PRIVATE RMP_DIALOGUE_EMBEDDED=1)
endfunction()

# The player's language, which src/rmp/text/text.cpp asks CoreFoundation for.
if(APPLE)
  target_link_libraries(rmp PUBLIC "-framework CoreFoundation")
endif()
if(NOT PRODUCTION_BUILD)
  target_link_libraries(rmp PUBLIC raymoblib)
endif()
rmp_apply_compile_flags(rmp)
rmp_apply_warnings(rmp)
rmp_apply_coverage(rmp)
else()
  message(STATUS "=== NO src/rmp/: no framework library, a plain C game ===")
endif()

# Designated initialisers out of declaration order -- `{ .grow_y = true,
# .width = 8 }` -- are an ERROR in GCC and only a warning in Clang, and Clang is
# the [dev] compiler: a game built clean on the laptop and failed on the GCC
# builds (Linux release, the BSDs) twenty minutes later. With this, Clang and
# AppleClang refuse it too, in the framework and -- PUBLIC -- in every game,
# example and test that links it. MSVC needs no flag: out of order is an error
# there already. Android's native build (raymob/app/src/main/cpp/CMakeLists.txt)
# carries the same flag.
set(RMP_STRICT_CXX_FLAGS "")
if(CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  set(RMP_STRICT_CXX_FLAGS -Werror=reorder-init-list)
endif()
# Only where there is a framework library: a game in plain C has deleted
# src/rmp/, and a C game has no designated initialisers to order.
if(TARGET rmp)
  target_compile_options(rmp PUBLIC $<$<COMPILE_LANGUAGE:CXX>:${RMP_STRICT_CXX_FLAGS}>)
endif()

# The proof, at every configure that builds the tests: what rmp hands every
# game, read back off the target, has to refuse the out-of-order initialiser.
# Unset first, because check_cxx_source_compiles caches its answer and a stale
# answer is exactly what would hide a flag that went away.
if(BUILD_TESTS AND TARGET rmp)
  include(CheckCXXSourceCompiles)
  get_target_property(_rmp_public_options rmp INTERFACE_COMPILE_OPTIONS)
  if(NOT _rmp_public_options)
    set(_rmp_public_options "")
  endif()
  string(REGEX REPLACE "\\$<\\$<COMPILE_LANGUAGE:CXX>:([^>]*)>" "\\1" _rmp_public_options
         "${_rmp_public_options}")
  # C++20 comes from CMAKE_CXX_STANDARD, which the check honours (CMP0067).
  set(CMAKE_REQUIRED_FLAGS "")
  set(CMAKE_REQUIRED_QUIET ON)
  foreach(_flag ${_rmp_public_options})
    string(APPEND CMAKE_REQUIRED_FLAGS " ${_flag}")
  endforeach()
  # The same box written in order has to compile, or the refusal below would
  # prove nothing but a broken command line.
  unset(RMP_IN_ORDER_INIT_COMPILES CACHE)
  check_cxx_source_compiles("
    struct Box { bool grow_x = false; float width = 0; bool grow_y = false; };
    int main() { Box b{ .width = 8, .grow_y = true }; return b.grow_y ? 0 : 1; }"
    RMP_IN_ORDER_INIT_COMPILES)
  unset(RMP_OUT_OF_ORDER_INIT_COMPILES CACHE)
  check_cxx_source_compiles("
    struct Box { bool grow_x = false; float width = 0; bool grow_y = false; };
    int main() { Box b{ .grow_y = true, .width = 8 }; return b.grow_y ? 0 : 1; }"
    RMP_OUT_OF_ORDER_INIT_COMPILES)
  unset(CMAKE_REQUIRED_FLAGS)
  unset(CMAKE_REQUIRED_QUIET)
  if(NOT RMP_IN_ORDER_INIT_COMPILES)
    message(FATAL_ERROR
      "The designated-initialiser check cannot compile even the correct version "
      "with the options rmp gives every game (${_rmp_public_options}), so it "
      "would prove nothing. See RMP_STRICT_CXX_FLAGS in CMakeLists.txt.")
  endif()
  if(RMP_OUT_OF_ORDER_INIT_COMPILES)
    message(FATAL_ERROR
      "A designated initialiser out of declaration order compiles with "
      "${CMAKE_CXX_COMPILER_ID} and the options rmp gives every game "
      "(${_rmp_public_options}). GCC refuses it, so a game that builds here "
      "fails on the GCC targets. RMP_STRICT_CXX_FLAGS in CMakeLists.txt is what "
      "makes Clang refuse it too.")
  endif()
  unset(RMP_IN_ORDER_INIT_COMPILES CACHE)
  unset(RMP_OUT_OF_ORDER_INIT_COMPILES CACHE)
endif()

# --- a game is a directory --------------------------------------------------
# rmp_add_game(<target> <dir>) builds <dir>/src/**.cpp (and .c) plus the entry
# point into one executable that links the framework. <dir>/include/ is on
# its include path if it exists, and <dir>/resources/ is its RESOURCES_PATH
# if it exists (the game's resources/ otherwise). The game itself is
# rmp_add_game(<project name> <this directory>), and every example is
# rmp_add_game(example_<area>_<name> examples/<area>/<name>) -- the same
# function, so an example is a game and a game is an example.
#
# A directory whose src/ holds no C++ at all -- examples/plain_c -- is plain
# raylib: its own main(), no entry point, no framework. It gets raylib and
# nothing else, which is the whole point of that example.
include(cmake/game_resources.cmake)
function(rmp_add_game NAME DIR)
  file(GLOB_RECURSE _game_sources CONFIGURE_DEPENDS
    "${DIR}/src/*.cpp"
    "${DIR}/src/*.c"
  )
  # The project's own src/ contains src/rmp/, which is the library above.
  list(FILTER _game_sources EXCLUDE REGEX "/src/rmp/")

  set(_plain_c TRUE)
  foreach(_s ${_game_sources})
    if(_s MATCHES "\\.cpp$")
      set(_plain_c FALSE)
    endif()
  endforeach()

  if(_plain_c)
    add_executable(${NAME} ${_game_sources})
    set_property(TARGET ${NAME} PROPERTY C_STANDARD 99)
    target_link_libraries(${NAME} PRIVATE raylib_static)
    # include/ for <rmp/config.h>, the [window] values as plain #defines,
    # tests/ for <smoke_test.h>, the CI hooks, and thirdparty/raymob for
    # <admob.h>, the ads as C functions -- no-ops off Android, where raymob's
    # own build puts it on the path (rmp/ads.h). All three are C. A C++ game
    # gets them from the framework library's include list; a plain C one has
    # none.
    target_include_directories(${NAME} PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/include"
                               "${CMAKE_CURRENT_SOURCE_DIR}/tests")
    target_include_directories(${NAME} SYSTEM PRIVATE
                               "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raymob")
    # A C++ executable gets libm through libstdc++; a C one has to ask --
    # where there is one: Microsoft's C runtime has the maths in it, and
    # asking lld-link for m.lib is an error.
    if(NOT RMP_MSVC_ABI)
      target_link_libraries(${NAME} PRIVATE m)
    endif()
  else()
    if(NOT TARGET rmp)
      message(FATAL_ERROR
        "${DIR}/src has C++ sources and there is no src/rmp/, so no framework to link "
        "them to. A C++ game keeps src/rmp/; a plain C game has no .cpp in src/ -- see "
        "examples/plain_c/src/main.c.")
    endif()
    add_executable(${NAME} ${_game_sources} "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/app/app.cpp")
    set_property(TARGET ${NAME} PROPERTY CXX_STANDARD 20)
    target_link_libraries(${NAME} PRIVATE rmp)
  endif()

  if(EXISTS "${DIR}/include")
    target_include_directories(${NAME} PRIVATE "${DIR}/include")
  endif()

  rmp_game_resources("${DIR}" _res _res_dir)
  target_compile_definitions(${NAME} PRIVATE RMP_RESOURCES_PATH="${_res}")
  if(NOT _plain_c)
    rmp_embed_dialogue(${NAME} "${_res_dir}")
  endif()
  if(_plain_c)
    if(PRODUCTION_BUILD)
      target_compile_definitions(${NAME} PRIVATE RMP_PRODUCTION_BUILD=1)
    else()
      target_compile_definitions(${NAME} PRIVATE RMP_PRODUCTION_BUILD=0)
    endif()
  endif()

  rmp_apply_compile_flags(${NAME})
  rmp_apply_link_flags(${NAME})
  rmp_apply_warnings(${NAME})

  if(EMSCRIPTEN)
    # -sUSE_GLFW=3 is NOT set here. raylib adds it itself, PUBLIC, and now only
    # for PLATFORM=Web — see the patch in thirdparty/raylib/src/CMakeLists.txt.
    # Setting it in both places would be two sources of truth for one flag, and
    # the one that drifts is always the copy.
    set_target_properties(${NAME} PROPERTIES
          SUFFIX ".html"
          # No ASYNCIFY, on purpose. It is only needed to run a synchronous while
          # loop in an asynchronous browser, and rmp/app.h hands the frame loop
          # to emscripten_set_main_loop instead. ASYNCIFY is not free: it
          # instruments every function that could be on the stack at a
          # suspension point, which is most of them, and charges for it in code
          # size and speed whether or not anything ever suspends. If you put a
          # while loop back, you have to put this back with it.
          # TOTAL_MEMORY and ALLOW_MEMORY_GROWTH come from [web] in the .toml.
          # The failure mode when it is too small is specific and worth knowing:
          # the tab dies with "Cannot enlarge memory arrays", not a raylib error.
          LINK_FLAGS "-s TOTAL_MEMORY=${TEMPLATE_WEB_TOTAL_MEMORY} \
-s ALLOW_MEMORY_GROWTH=${TEMPLATE_WEB_ALLOW_MEMORY_GROWTH} \
-lidbfs.js --pre-js ${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/rmp_web_name.js \
--pre-js ${CMAKE_CURRENT_SOURCE_DIR}/cmake/web/rmp_web.js \
--preload-file ${_res_dir}@/resources/"
      )
  endif()
endfunction()

# --- the game ---------------------------------------------------------------
rmp_add_game("${CMAKE_PROJECT_NAME}" "${CMAKE_CURRENT_SOURCE_DIR}")

# The Windows icon. Windows keeps the icon INSIDE the .exe as a resource, so a
# PNG is not enough: tools/configure.py turns [icon] source into a
# multi-resolution .ico and the one-line .rc below, and the resource compiler
# embeds it. Missing is fine on a developer's machine -- the generator skips it
# when Pillow is not installed, and an icon is cosmetic -- but not in a release:
# the Windows jobs install Pillow and fail an .exe without the icon
# (tools/binary_check.py --require-icon). The game only: an example has no icon.
if(WIN32 AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/app_icon.rc")
  enable_language(RC)
  target_sources("${CMAKE_PROJECT_NAME}" PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/app_icon.rc")
endif()

message(STATUS "=== RESOURCES PATH: ${RESOURCES_PATH} ===")

# --- an example, PLAYED: tests/e2e/ ------------------------------------------
# rmp_add_e2e(<target> <dir> <area/name>) is the example in <dir> exactly as
# rmp_add_game() builds it -- its main.cpp and its entry point included -- plus
# tests/e2e/driver.cpp, which installs itself before main() and plays
# tests/e2e/<area/name>.e2e through the clock, input, UI, save and audio seams,
# comparing every shot with tests/e2e/golden/<area/name>/<shot>.png. The game
# does not know. Out of example_targets.txt, whose count is asserted against
# the tree; tools/examples_build.sh runs what e2e_targets.txt lists. Framework
# only: a game made with `rmp new` has no tests/e2e/.
#
# And out of `all`: `tools/examples_build.sh boot` builds everything else and
# plays none of these, and its `e2e` half builds exactly these by name -- two
# CI jobs side by side, neither building what the other runs.
#
# The driver, the script reader and the comparison are compiled ONCE, into
# rmp_e2e_driver, an object library -- objects, not an archive, or the linker
# would leave out the driver, which nothing calls: it installs itself. What
# one target plays is four strings in a file of its own (tests/e2e/target.h).
# They were -D defines on the driver, which compiled it sixteen times in every
# e2e build and had clang-tidy read it sixteen times.
function(rmp_add_e2e NAME DIR REL)
  rmp_add_game(${NAME} "${DIR}")
  set_property(TARGET ${NAME} PROPERTY EXCLUDE_FROM_ALL TRUE)
  if(NOT TARGET rmp_e2e_driver)
    add_library(rmp_e2e_driver OBJECT
      "${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/driver.cpp"
      "${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/script.cpp"
      "${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/compare.cpp")
    set_property(TARGET rmp_e2e_driver PROPERTY CXX_STANDARD 20)
    set_property(TARGET rmp_e2e_driver PROPERTY EXCLUDE_FROM_ALL TRUE)
    target_link_libraries(rmp_e2e_driver PRIVATE rmp)
    # The seams it drives are the framework's private ones: src/rmp/internal.h
    # and its neighbours, the way tests/platformer_play.cpp reaches them.
    target_include_directories(rmp_e2e_driver PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp")
    rmp_apply_compile_flags(rmp_e2e_driver)
    rmp_apply_warnings(rmp_e2e_driver)
  endif()
  # Beside e2e/, not in it: that folder is what a failed shot leaves, and
  # CI uploads it.
  set(_target_file "${CMAKE_BINARY_DIR}/e2e_target/${NAME}.cpp")
  file(CONFIGURE OUTPUT "${_target_file}" @ONLY CONTENT
"// Written by CMakeLists.txt (rmp_add_e2e) for @NAME@: what it plays.
#include \"${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/target.h\"

constinit const std::string_view e2e::target::SCRIPT =
    \"${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/${REL}.e2e\";
constinit const std::string_view e2e::target::GOLDEN =
    \"${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/golden/${REL}\";
constinit const std::string_view e2e::target::OUT = \"${CMAKE_BINARY_DIR}/e2e/${REL}\";
constinit const std::string_view e2e::target::NAME = \"${REL}\";
")
  target_sources(${NAME} PRIVATE $<TARGET_OBJECTS:rmp_e2e_driver> "${_target_file}")
endfunction()

# --- the examples -----------------------------------------------------------
# Every examples/<area>/<name>/ (and examples/<name>/) with a src/main.cpp or a
# src/main.c is a game: rmp_add_game(example_<area>_<name>). An example
# directory with sources but NO main -- examples/platform/03_minimal_includes,
# whose whole job is to prove rmp/ui.h stands alone -- is compiled as an object
# library, which is the check without a link. RMP_EXAMPLE_TARGETS lists what
# was made, and tools/examples_build.sh asserts the count against the tree so
# a glob that stops matching cannot look like a folder where everything passes.
if(RMP_BUILD_EXAMPLES)
  set(RMP_EXAMPLE_TARGETS "")
  file(GLOB _rmp_example_mains
    "${CMAKE_CURRENT_SOURCE_DIR}/examples/*/*/src/main.cpp"
    "${CMAKE_CURRENT_SOURCE_DIR}/examples/*/*/src/main.c"
    "${CMAKE_CURRENT_SOURCE_DIR}/examples/*/src/main.cpp"
    "${CMAKE_CURRENT_SOURCE_DIR}/examples/*/src/main.c"
  )
  list(SORT _rmp_example_mains)
  foreach(_main ${_rmp_example_mains})
    get_filename_component(_src_dir "${_main}" DIRECTORY)
    get_filename_component(_dir "${_src_dir}" DIRECTORY)
    file(RELATIVE_PATH _rel "${CMAKE_CURRENT_SOURCE_DIR}/examples" "${_dir}")
    string(REPLACE "/" "_" _name "${_rel}")
    set(_target "example_${_name}")
    rmp_add_game(${_target} "${_dir}")
    list(APPEND RMP_EXAMPLE_TARGETS ${_target})
    # A script makes it an e2e target too. Only a C++ example: the driver
    # drives rmp's seams, and a plain C one has no framework to drive.
    if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/${_rel}.e2e")
      if(NOT _main MATCHES "main\\.cpp$")
        message(FATAL_ERROR "tests/e2e/${_rel}.e2e plays examples/${_rel}, which is plain C: "
          "the e2e driver plays a game through rmp's seams, and it has none.")
      endif()
      rmp_add_e2e("e2e_${_name}" "${_dir}" "${_rel}")
      list(APPEND RMP_E2E_TARGETS "e2e_${_name}")
      list(APPEND _rmp_e2e_played "${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/${_rel}.e2e")
    endif()
  endforeach()

  # A script nothing plays is a test that never runs, and it looks exactly like
  # one that passes: its example was renamed, or it was put in the wrong folder.
  file(GLOB_RECURSE _rmp_e2e_scripts CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/*.e2e")
  foreach(_script ${_rmp_e2e_scripts})
    if(NOT _script IN_LIST _rmp_e2e_played)
      file(RELATIVE_PATH _orphan "${CMAKE_CURRENT_SOURCE_DIR}" "${_script}")
      message(FATAL_ERROR "${_orphan} plays no example: it has to be "
        "tests/e2e/<area>/<name>.e2e for an examples/<area>/<name>/src/main.cpp.")
    endif()
  endforeach()

  # The header-only examples: a src/ with .cpp files and no main.
  file(GLOB _rmp_example_src_dirs
    "${CMAKE_CURRENT_SOURCE_DIR}/examples/*/*/src"
    "${CMAKE_CURRENT_SOURCE_DIR}/examples/*/src"
  )
  foreach(_src_dir ${_rmp_example_src_dirs})
    if(EXISTS "${_src_dir}/main.cpp" OR EXISTS "${_src_dir}/main.c")
      continue()
    endif()
    file(GLOB_RECURSE _srcs CONFIGURE_DEPENDS "${_src_dir}/*.cpp")
    if(NOT _srcs)
      continue()
    endif()
    get_filename_component(_dir "${_src_dir}" DIRECTORY)
    file(RELATIVE_PATH _rel "${CMAKE_CURRENT_SOURCE_DIR}/examples" "${_dir}")
    string(REPLACE "/" "_" _name "${_rel}")
    set(_target "example_${_name}")
    add_library(${_target} OBJECT ${_srcs})
    set_property(TARGET ${_target} PROPERTY CXX_STANDARD 20)
    target_link_libraries(${_target} PRIVATE rmp)
    rmp_apply_compile_flags(${_target})
    rmp_apply_warnings(${_target})
    if(EXISTS "${_dir}/include")
      target_include_directories(${_target} PRIVATE "${_dir}/include")
    endif()
    list(APPEND RMP_EXAMPLE_TARGETS ${_target})
  endforeach()

  list(LENGTH RMP_EXAMPLE_TARGETS _n)
  message(STATUS "=== EXAMPLES: ${_n} targets ===")
  file(WRITE "${CMAKE_BINARY_DIR}/example_targets.txt" "")
  foreach(_t ${RMP_EXAMPLE_TARGETS})
    file(APPEND "${CMAKE_BINARY_DIR}/example_targets.txt" "${_t}\n")
  endforeach()
  list(LENGTH RMP_E2E_TARGETS _n)
  message(STATUS "=== E2E: ${_n} scripts ===")
  file(WRITE "${CMAKE_BINARY_DIR}/e2e_targets.txt" "")
  foreach(_t ${RMP_E2E_TARGETS})
    file(APPEND "${CMAKE_BINARY_DIR}/e2e_targets.txt" "${_t}\n")
  endforeach()
endif()

# --- tcc's launcher, read by clang-tidy ---------------------------------------
# cmake/tcc_fixup.c is compiled by cmake/tcc.cmake while configuring, with tcc,
# where no compile database sees it. An object library out of `all`, defined
# with the tests, gives tools/lint.sh the entry it reads it with; nothing ever
# builds it.
if(BUILD_TESTS AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/cmake/tcc_fixup.c")
  add_library(tcc_fixup_lint OBJECT EXCLUDE_FROM_ALL "${CMAKE_CURRENT_SOURCE_DIR}/cmake/tcc_fixup.c")
  rmp_apply_warnings(tcc_fixup_lint)
endif()

# --- the platformer, PLAYED -------------------------------------------------
# tests/platformer_play.cpp drives examples/games/07_platformer's own sources
# through the real loop, with the keys fed through the input and UI seams, to
# the flag and to game over. Not an example, so not in RMP_EXAMPLE_TARGETS
# (whose count is asserted against the tree); tools/examples_build.sh runs it
# after booting them. Defined with BUILD_TESTS too, so the lint configure has a
# compile_commands.json entry for it -- but out of `all` there, so `rmp test`
# never compiles the game for it.
set(_platformer "${CMAKE_CURRENT_SOURCE_DIR}/examples/games/07_platformer")
if((RMP_BUILD_EXAMPLES OR BUILD_TESTS) AND EXISTS "${_platformer}/src/main.cpp")
  file(GLOB_RECURSE _platformer_sources CONFIGURE_DEPENDS "${_platformer}/src/*.cpp")
  list(FILTER _platformer_sources EXCLUDE REGEX "/src/main\\.cpp$")
  add_executable(platformer_play ${_platformer_sources}
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/platformer_play.cpp"
    "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/app/app.cpp")
  set_property(TARGET platformer_play PROPERTY CXX_STANDARD 20)
  if(NOT RMP_BUILD_EXAMPLES)
    set_property(TARGET platformer_play PROPERTY EXCLUDE_FROM_ALL TRUE)
  endif()
  target_link_libraries(platformer_play PRIVATE rmp)
  target_include_directories(platformer_play PRIVATE "${_platformer}/include"
    "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp")
  target_compile_definitions(platformer_play PRIVATE RMP_RESOURCES_PATH="${_platformer}/resources/")
  rmp_apply_compile_flags(platformer_play)
  rmp_apply_link_flags(platformer_play)
  rmp_apply_warnings(platformer_play)
endif()

# --- rmp::input, through the real runner ---------------------------------------
# tests/input_play.cpp: one RMP_ENTRY_POINT program that reads the input in the
# shape a game with its own hooks does, and then through frame() as RMP_GAME
# does, and checks each press is seen exactly once. Same arrangement as the
# platformer above: built with the examples, run by tools/examples_build.sh.
if((RMP_BUILD_EXAMPLES OR BUILD_TESTS) AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/input_play.cpp")
  add_executable(input_play
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/input_play.cpp"
    "${CMAKE_CURRENT_SOURCE_DIR}/src/rmp/app/app.cpp")
  set_property(TARGET input_play PROPERTY CXX_STANDARD 20)
  if(NOT RMP_BUILD_EXAMPLES)
    set_property(TARGET input_play PROPERTY EXCLUDE_FROM_ALL TRUE)
  endif()
  rmp_link_framework(input_play)
  target_compile_definitions(input_play PRIVATE RMP_RESOURCES_PATH="${RESOURCES_PATH}")
  rmp_apply_compile_flags(input_play)
  rmp_apply_link_flags(input_play)
  rmp_apply_warnings(input_play)
endif()

# --- rres resource packing --------------------------------------------------
# Open packing tool (alternative to the paid rrespacker). Standalone C, no raylib.
# tiny-AES-c and monocypher are its translation units too, not #included .c
# files, so the analyzer reads them as declarations: tests/configure_test.py
# (RresPackTest) builds exactly this list. Vendored, so compiled quietly, like
# raylib above.
set(_rres_pack_vendored
  "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/rres/external/aes.c"
  "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/rres/external/monocypher.c")
add_executable(rres_pack tools/rres_pack.c tools/md5.c ${_rres_pack_vendored})
set_source_files_properties(${_rres_pack_vendored} PROPERTIES
  COMPILE_OPTIONS "$<IF:$<C_COMPILER_ID:MSVC>,/w,-w>")
target_include_directories(rres_pack PRIVATE tools)
target_include_directories(rres_pack SYSTEM PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/rres")
rmp_apply_warnings(rres_pack)

# Pack every loose resource into resources.rres (AES-encrypted), the folders
# below resources/ too: the packer runs inside resources/ and stores each file
# under its path there ("maps/town.ldtk"), the name a game loads it by. The
# pack used to be flat, and a file in a subfolder was not packed at all: the
# four targets that ship resources.rres alone (Linux x64/arm64, Windows x64,
# macOS) would have shipped a release without it.
#
# LIST_DIRECTORIES false is load-bearing. file(GLOB) lists directories by
# default, and fopen() on a directory succeeds on glibc, so a folder would be
# packed as a resource.
#
# Streamed music is the one thing a release still reads from outside the pack:
# LoadMusicStream opens the file itself (drwav/drmp3/jar_xm take a path, by
# design: the point is not to hold the song in memory), so it never reaches the
# loader hook that serves everything else.
set(_RES_DIR "${CMAKE_CURRENT_SOURCE_DIR}/resources")
file(GLOB_RECURSE PACK_FILES LIST_DIRECTORIES false CONFIGURE_DEPENDS RELATIVE "${_RES_DIR}"
     "${_RES_DIR}/*")
list(FILTER PACK_FILES EXCLUDE REGEX "\\.rres$")
list(SORT PACK_FILES)
add_custom_target(pack_resources
  COMMAND $<TARGET_FILE:rres_pack> "${_RES_DIR}/resources.rres" "${RRES_PACK_PASSWORD}" ${PACK_FILES}
  WORKING_DIRECTORY "${_RES_DIR}"
  DEPENDS rres_pack
  COMMENT "Packing resources into resources.rres (AES)"
)

# --- unit tests (doctest) ---------------------------------------------------
# No window, no GPU, milliseconds. Every tests/*_test.cpp except the one that
# has its own main() is globbed in, so a new test file needs no CMake edit; the
# framework comes from the `rmp` library, so a new framework file needs none
# either. (That list used to be seventeen paths written by hand.)
#
#   cmake --preset debug -DBUILD_TESTS=ON && cmake --build --preset debug --target unit_test
#   ./build/debug/unit_test -ts=random
option(BUILD_TESTS "Build the doctest unit tests" OFF)
if(BUILD_TESTS)
  # CONFIGURE_DEPENDS, and it is not a nicety: without it a NEW test file is
  # simply not compiled until somebody happens to reconfigure, and a test that
  # does not run looks exactly like a test that passes. tests/input_test.cpp
  # was written, built and reported green while never having been in the binary.
  file(GLOB UNIT_TEST_SOURCES CONFIGURE_DEPENDS
       "${CMAKE_CURRENT_SOURCE_DIR}/tests/*_test.cpp")
  # The two UI tests with a main() of their own, built under BUILD_UI_TESTS.
  list(REMOVE_ITEM UNIT_TEST_SOURCES "${CMAKE_CURRENT_SOURCE_DIR}/tests/ui_layout_test.cpp"
       "${CMAKE_CURRENT_SOURCE_DIR}/tests/ui_render_test.cpp")
endif()
# A game made with `rmp new` has tests/smoke_test.h and no tests, and its copy
# of CMakePresets.json still has the `lint` preset, which asks for them: with
# nothing to build, there is no target. The framework's unit stage builds
# unit_test BY NAME, so a framework that lost its tests fails there, loudly.
if(BUILD_TESTS AND UNIT_TEST_SOURCES)
  add_executable(unit_test ${UNIT_TEST_SOURCES})
  # Plain C games have no framework target to instrument.
  if(TARGET rmp)
    target_compile_definitions(rmp PRIVATE RMP_TEST_SCENE_WALKS=1)
    target_compile_definitions(unit_test PRIVATE RMP_TEST_SCENE_WALKS=1)
  endif()
  set_property(TARGET unit_test PROPERTY CXX_STANDARD 20)
  # The e2e script's grammar and the pixel comparison, which tests/e2e_test.cpp
  # checks without playing anything.
  if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/script.cpp")
    target_sources(unit_test PRIVATE
      "${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/script.cpp"
      "${CMAKE_CURRENT_SOURCE_DIR}/tests/e2e/compare.cpp")
  endif()
  # raylib's software renderer, called below its API for tests/rlsw_test.cpp.
  # C, because rlsw.h is; compiled quietly, like the raylib target, because
  # all of rlsw.h comes in with it.
  if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/rlsw_sample.c")
    target_sources(unit_test PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/tests/rlsw_sample.c")
    set_source_files_properties("${CMAKE_CURRENT_SOURCE_DIR}/tests/rlsw_sample.c"
      PROPERTIES COMPILE_OPTIONS "$<IF:$<C_COMPILER_ID:MSVC>,/w,-w>")
  endif()
  # SYSTEM for doctest, so its 9 000 lines of macros are not ours to fix.
  target_include_directories(unit_test SYSTEM PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/doctest"
  )
  target_compile_definitions(unit_test PRIVATE RMP_RESOURCES_PATH="${RESOURCES_PATH}")
  # An absolute path, so a fixture is found whatever directory the test binary
  # is run from. `rmp test` runs it from the repo root and CI does too, but
  # "works from the directory we happen to use" is how a test starts failing for
  # somebody with a different habit.
  target_compile_definitions(unit_test PRIVATE
    RMP_TEST_FIXTURES="${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/")
  # The library calls raylib's Unload* functions, so this DOES link raylib —
  # but it never opens a window. The tests use zeroed payloads, and raylib's
  # unloaders are defined on those: UnloadImage is free(nullptr), UnloadTexture
  # guards on id > 0. That is what makes reference counting a unit test.
  rmp_link_framework(unit_test)
  rmp_apply_compile_flags(unit_test)
  rmp_apply_warnings(unit_test)

  # The proof that the sanitizers report what they are there for: a program
  # that leaks, overflows a buffer and overflows an int on request, which
  # tests/sanitize_test.cpp runs and reads. The leak is in OUR frame, so a
  # suppression that swallowed our own code would turn it silent -- and the
  # test red. Built with the same flags as everything else, and before the
  # tests, which find it through RMP_SANITIZER_CANARY.
  if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/sanitizer_canary.cpp")
    add_executable(sanitizer_canary "${CMAKE_CURRENT_SOURCE_DIR}/tests/sanitizer_canary.cpp")
    set_property(TARGET sanitizer_canary PROPERTY CXX_STANDARD 20)
    rmp_apply_compile_flags(sanitizer_canary)
    rmp_apply_warnings(sanitizer_canary)
    add_dependencies(unit_test sanitizer_canary)
    target_compile_definitions(unit_test PRIVATE
      RMP_SANITIZER_CANARY="$<TARGET_FILE:sanitizer_canary>")
  endif()
  # ThreadSanitizer's own probe (Omar, 2026-12-12), a program of its own: a
  # thread in sanitizer_canary made its LeakSanitizer probe miss.
  if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/race_canary.cpp")
    add_executable(race_canary "${CMAKE_CURRENT_SOURCE_DIR}/tests/race_canary.cpp")
    set_property(TARGET race_canary PROPERTY CXX_STANDARD 20)
    find_package(Threads REQUIRED)
    target_link_libraries(race_canary PRIVATE Threads::Threads)
    rmp_apply_compile_flags(race_canary)
    rmp_apply_warnings(race_canary)
    add_dependencies(unit_test race_canary)
    target_compile_definitions(unit_test PRIVATE RMP_RACE_CANARY="$<TARGET_FILE:race_canary>")
  endif()

  # A DRM/KMS game's ways of ending -- a crash, abort(), a kill, a sanitizer's
  # report -- on a pseudo-terminal tests/console_test.cpp makes, to see that
  # src/rmp/app/console.cpp puts the terminal back after each. Linux's, like the
  # terminal it guards; with the framework, and the flags of everything else.
  if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/console_canary.cpp"
     AND CMAKE_SYSTEM_NAME STREQUAL "Linux")
    add_executable(console_canary "${CMAKE_CURRENT_SOURCE_DIR}/tests/console_canary.cpp")
    set_property(TARGET console_canary PROPERTY CXX_STANDARD 20)
    rmp_link_framework(console_canary)
    rmp_apply_compile_flags(console_canary)
    rmp_apply_warnings(console_canary)
    add_dependencies(unit_test console_canary)
    target_compile_definitions(unit_test PRIVATE
      RMP_CONSOLE_CANARY="$<TARGET_FILE:console_canary>")
  endif()
endif()

# The game's own tests, tests/game/ into game_test, in a game and here alike.
include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/game_tests.cmake")

# The deep tests -- property_test and the fuzz targets -- are the framework's
# alone: tests/deep.cmake is not in a game, and OPTIONAL makes this line
# nothing there.
include("${CMAKE_CURRENT_SOURCE_DIR}/tests/deep.cmake" OPTIONAL)

# --- Headless UI layout test ------------------------------------------------
# Off by default: it is a developer tool, not part of a game build. The layout
# runs with the text measurement, the pointer and the viewport all injected, so
# it needs no window, no GL context and no display — which is what lets it run
# in a container.
#
#   cmake --preset debug -DBUILD_UI_TESTS=ON
#   cmake --build --preset debug --target ui_layout_test && ./build/debug/ui_layout_test
option(BUILD_UI_TESTS "Build the headless UI layout test" OFF)
if(BUILD_UI_TESTS AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/ui_layout_test.cpp")
  add_executable(ui_layout_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/ui_layout_test.cpp")
  set_property(TARGET ui_layout_test PROPERTY CXX_STANDARD 20)
  target_compile_definitions(ui_layout_test PRIVATE RMP_RESOURCES_PATH="${RESOURCES_PATH}")
  # raylib is linked but never asked to open anything: MeasureTextEx and the
  # drawing calls are all behind the injected seams.
  rmp_link_framework(ui_layout_test)
  rmp_apply_compile_flags(ui_layout_test)
  rmp_apply_warnings(ui_layout_test)
endif()

# --- UI on a real GPU -------------------------------------------------------
# The one UI test that opens a window. overlay()'s blur is a shader, and
# raylib's software renderer has none, so this draws on the desktop's GL -- a
# hidden window, Mesa's llvmpipe under xvfb-run in CI -- and reads the pixels
# back. Under the layout test's option, so the lint preset gives it a
# compile_commands.json entry too.
#
#   cmake --preset debug -DBUILD_UI_TESTS=ON
#   cmake --build --preset debug --target ui_render_test && ./build/debug/ui_render_test
if(BUILD_UI_TESTS AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/ui_render_test.cpp")
  add_executable(ui_render_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/ui_render_test.cpp")
  set_property(TARGET ui_render_test PROPERTY CXX_STANDARD 20)
  target_compile_definitions(ui_render_test PRIVATE RMP_RESOURCES_PATH="${RESOURCES_PATH}")
  rmp_link_framework(ui_render_test)
  rmp_apply_compile_flags(ui_render_test)
  rmp_apply_warnings(ui_render_test)
endif()

# Remove the generated pack (e.g. to fall back to loose files in dev).
add_custom_target(unpack_resources
  COMMAND ${CMAKE_COMMAND} -E rm -f "${CMAKE_CURRENT_SOURCE_DIR}/resources/resources.rres"
  COMMENT "Removing resources.rres (back to loose files)"
)

# if you want to see the assembler
# This target generates .s (assembler) files for all sources in the project
# Compatible with GCC/Clang/MinGW and MSVC

# Determine optimization flag based on build type
if(PRODUCTION_BUILD)
  set(ASM_OPT_FLAGS "-O3")
else()
  set(ASM_OPT_FLAGS "-O0")
endif()

# Create defines based on build type (same as the main target)
if(PRODUCTION_BUILD)
  set(ASM_PROD_BUILD "1")
else()
  set(ASM_PROD_BUILD "0")
endif()

# Include paths needed to recompile the sources standalone
set(ASM_INCLUDE_FLAGS
  "-I${CMAKE_CURRENT_SOURCE_DIR}/include"
  "-I${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raylib/src"
  "-I${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/rres"
  "-I${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raymob"
  "-I${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/clay"
  "-I${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/cute_aseprite"
  "-I${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/cute_tiled"
  "-I${CMAKE_CURRENT_SOURCE_DIR}/thirdparty"
  "-I${CMAKE_CURRENT_SOURCE_DIR}/tests"
)

# Create a header file that defines RMP_RESOURCES_PATH as a string literal (with quotes included)
# This allows proper string concatenation in C preprocessor
file(WRITE ${CMAKE_BINARY_DIR}/asm_defines.h "#pragma once
#define RMP_RESOURCES_PATH \"${RESOURCES_PATH}\"
")

# Add assembler target
# Generates the .s file for src/main.cpp
if(MSVC)
  # MSVC: wrapper batch script invoked through cmd.exe
  string(JOIN " " ASM_INCLUDES_STR ${ASM_INCLUDE_FLAGS})
  file(WRITE "${CMAKE_BINARY_DIR}/generate_asm.bat" "\
@echo off
cd /D ${CMAKE_CURRENT_SOURCE_DIR}
\"${CMAKE_CXX_COMPILER}\" -S -fverbose-asm ${ASM_OPT_FLAGS} ${ASM_INCLUDES_STR} -DRMP_PRODUCTION_BUILD=${ASM_PROD_BUILD} -include ${CMAKE_BINARY_DIR}/asm_defines.h %* -o ${CMAKE_BINARY_DIR}/main.s
")
  add_custom_target(assembler
    COMMAND cmd /C ${CMAKE_BINARY_DIR}/generate_asm.bat ${CMAKE_CURRENT_SOURCE_DIR}/src/main.cpp
    COMMENT "Generating assembler files"
    VERBATIM
  )
else()
  # GCC/Clang/MinGW: invoke the compiler directly (cmd.exe does not exist on Unix)
  add_custom_target(assembler
    COMMAND ${CMAKE_CXX_COMPILER} -S -fverbose-asm ${ASM_OPT_FLAGS} ${ASM_INCLUDE_FLAGS}
            -DRMP_PRODUCTION_BUILD=${ASM_PROD_BUILD}
            -include ${CMAKE_BINARY_DIR}/asm_defines.h
            ${CMAKE_CURRENT_SOURCE_DIR}/src/main.cpp
            -o ${CMAKE_BINARY_DIR}/main.s
    COMMENT "Generating assembler files"
    VERBATIM
  )
endif()
