# What a tree gave up to get built (Omar, 2026-12-08: a build degrades with a
# warning, and never dies, where what it makes is still the game).
#
# Every such warning goes through rmp_degraded(what, text...): it is said as a
# WARNING, as before, and written as ONE line to rmp-degraded.txt in the tree,
#
#     <tree>: <what>: <the warning on one line>
#
# which the first include of this file in a configure starts empty, so the file
# says what THIS configure left out. CI uploads the file of every tree a target's
# job built, and the `warnings` job of ci.yml zips them, a .txt per target
# (tools/build_warnings.py), and names on the run's page every target that
# degraded. A compiler's warning is not one of these: this is what the BUILD
# left out -- link-time optimisation, a hardening flag, PIE, a display protocol,
# a sanitizer. UPX, which packs after the build, writes its own line
# (tools/upx_pack.sh).
include_guard(GLOBAL)

set(RMP_DEGRADED_FILE "${CMAKE_BINARY_DIR}/rmp-degraded.txt")
file(WRITE "${RMP_DEGRADED_FILE}" "")

function(rmp_degraded what)
  # Each piece by its ARGV<n>, never through ARGN: ARGN is a list, so a ; in
  # the text -- sanitize.cmake's sentences have several, a probe's output may
  # -- split it, and joining the pieces lost every one.
  set(_text "")
  if(ARGC GREATER 1)
    math(EXPR _last "${ARGC} - 1")
    foreach(_i RANGE 1 ${_last})
      string(APPEND _text "${ARGV${_i}}")
    endforeach()
  endif()
  message(WARNING "${_text}")
  get_filename_component(_tree "${CMAKE_BINARY_DIR}" NAME)
  string(REGEX REPLACE "[ \t\r\n]+" " " _line "${_text}")
  string(STRIP "${_line}" _line)
  file(APPEND "${RMP_DEGRADED_FILE}" "${_tree}: ${what}: ${_line}\n")
endfunction()
