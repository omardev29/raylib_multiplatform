# [linux] protocol: which display protocols GLFW carries into a desktop Linux
# (or BSD) binary -- "x11", "wayland", or both, in TEMPLATE_LINUX_PROTOCOLS,
# which tools/configure.py writes from the .toml. GLFW builds every one it is
# given and picks between them at startup (GLFW_ANY_PLATFORM, which honours
# XDG_SESSION_TYPE), so a binary with both gets each session natively.
#
# Each one asked for is looked for first, the way GLFW itself will look for it,
# because GLFW's answer to a missing header is a FATAL_ERROR: one machine
# without libxrandr-dev was a build that could not be made at all. Here a
# protocol this machine cannot build is left out, with a warning that says
# what the binary loses and which packages bring it back; the build stops only
# when none is left. RMP_REQUIRE_PROTOCOLS=1 in the environment makes a missing
# one an error -- CI sets it, so what CI ships always carries what the .toml
# says (Omar, 2026-12-08: degrade with a clear warning, never die, where a
# build can still be made).
#
# Sets GLFW_BUILD_X11 and GLFW_BUILD_WAYLAND in the cache, and
# RMP_LINUX_PROTOCOLS_BUILT to the list it kept.

include("${CMAKE_CURRENT_LIST_DIR}/degraded.cmake")

set(_rmp_wanted "${TEMPLATE_LINUX_PROTOCOLS}")
if(_rmp_wanted STREQUAL "")
  set(_rmp_wanted x11)
endif()

# x11: everything GLFW's src/CMakeLists.txt refuses to go without.
function(_rmp_x11_missing out)
  find_package(X11 QUIET)
  set(_missing "")
  if(NOT X11_FOUND OR NOT X11_X11_INCLUDE_PATH)
    list(APPEND _missing "Xlib (libx11-dev)")
  endif()
  foreach(_part Xrandr Xinerama Xkb Xcursor Xi Xshape)
    if(NOT X11_${_part}_INCLUDE_PATH)
      if(_part STREQUAL "Xrandr")
        list(APPEND _missing "RandR (libxrandr-dev)")
      elseif(_part STREQUAL "Xinerama")
        list(APPEND _missing "Xinerama (libxinerama-dev)")
      elseif(_part STREQUAL "Xkb")
        list(APPEND _missing "XKB (libx11-dev)")
      elseif(_part STREQUAL "Xcursor")
        list(APPEND _missing "Xcursor (libxcursor-dev)")
      elseif(_part STREQUAL "Xi")
        list(APPEND _missing "XInput (libxi-dev)")
      else()
        list(APPEND _missing "X Shape (libxext-dev)")
      endif()
    endif()
  endforeach()
  list(REMOVE_DUPLICATES _missing)
  set(${out} "${_missing}" PARENT_SCOPE)
endfunction()

# wayland: the pkg-config modules and the scanner GLFW's CMake asks for.
function(_rmp_wayland_missing out)
  set(_missing "")
  find_package(PkgConfig QUIET)
  if(NOT PKG_CONFIG_FOUND)
    list(APPEND _missing "pkg-config (pkg-config)")
  else()
    foreach(_module wayland-client wayland-cursor wayland-egl xkbcommon)
      string(MAKE_C_IDENTIFIER "RMP_PC_${_module}" _var)
      pkg_check_modules(${_var} QUIET ${_module})
      if(NOT ${_var}_FOUND)
        if(_module STREQUAL "xkbcommon")
          list(APPEND _missing "xkbcommon (libxkbcommon-dev)")
        else()
          list(APPEND _missing "${_module} (libwayland-dev)")
        endif()
      endif()
    endforeach()
  endif()
  find_program(WAYLAND_SCANNER_EXECUTABLE NAMES wayland-scanner)
  if(NOT WAYLAND_SCANNER_EXECUTABLE)
    list(APPEND _missing "wayland-scanner (libwayland-bin)")
  endif()
  set(${out} "${_missing}" PARENT_SCOPE)
endfunction()

set(RMP_LINUX_PROTOCOLS_BUILT "")
foreach(_protocol IN LISTS _rmp_wanted)
  if(_protocol STREQUAL "x11")
    set(_rmp_name "X11")
    _rmp_x11_missing(_rmp_missing)
    set(_rmp_loss "it will not open a window on an X11 session; on a Wayland desktop it still runs natively")
  elseif(_protocol STREQUAL "wayland")
    set(_rmp_name "Wayland")
    _rmp_wayland_missing(_rmp_missing)
    set(_rmp_loss "on a Wayland desktop it runs through XWayland instead of natively, where fractional scaling and per-monitor DPI behave worse")
  else()
    message(FATAL_ERROR "[linux] protocol: unknown protocol '${_protocol}' -- tools/configure.py refuses it; run it again")
  endif()
  if(_rmp_missing STREQUAL "")
    list(APPEND RMP_LINUX_PROTOCOLS_BUILT ${_protocol})
    continue()
  endif()
  list(JOIN _rmp_missing ", " _rmp_missing_text)
  set(_rmp_said "[linux] protocol asks for ${_rmp_name} (\"${_protocol}\"), and this machine has no ${_rmp_missing_text}.")
  if("$ENV{RMP_REQUIRE_PROTOCOLS}" STREQUAL "1")
    message(FATAL_ERROR "${_rmp_said}\nRMP_REQUIRE_PROTOCOLS=1: a binary without ${_rmp_name} is not built here. Install them.")
  endif()
  rmp_degraded("display protocol" "${_rmp_said}\n"
    "The game is built WITHOUT ${_rmp_name}: ${_rmp_loss}.\n"
    "Install them and configure again to put it back, or take \"${_protocol}\" out of [linux] protocol to say so.")
endforeach()

if(RMP_LINUX_PROTOCOLS_BUILT STREQUAL "")
  message(FATAL_ERROR
    "[linux] protocol = ${_rmp_wanted}, and this machine can build none of them, so the game "
    "would have no way to open a window. The warnings above name what is missing.\n"
    "On Debian and Ubuntu: sudo apt install libx11-dev libxrandr-dev libxinerama-dev "
    "libxcursor-dev libxi-dev libxext-dev (X11), or libwayland-dev libxkbcommon-dev "
    "pkg-config (Wayland).")
endif()

if("x11" IN_LIST RMP_LINUX_PROTOCOLS_BUILT)
  set(GLFW_BUILD_X11 ON CACHE BOOL "" FORCE)
else()
  set(GLFW_BUILD_X11 OFF CACHE BOOL "" FORCE)
endif()
if("wayland" IN_LIST RMP_LINUX_PROTOCOLS_BUILT)
  set(GLFW_BUILD_WAYLAND ON CACHE BOOL "" FORCE)
else()
  set(GLFW_BUILD_WAYLAND OFF CACHE BOOL "" FORCE)
endif()
list(JOIN RMP_LINUX_PROTOCOLS_BUILT " and " _rmp_built_text)
message(STATUS "=== LINUX: ${_rmp_built_text}, chosen at startup ===")
