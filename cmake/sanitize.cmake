# cmake/sanitize.cmake -- what a Debug build is checked with while it runs.
#
# Included by CMakeLists.txt after project() and only when PRODUCTION_BUILD is
# off: nothing in here can reach a build that ships. It provides one function,
# rmp_apply_debug_checks(<target>), which rmp_apply_compile_flags() calls for
# every target it compiles in Debug -- raylib, the framework, the game, every
# example and every test -- so the C++ that shares STL containers is all
# instrumented the same way.
#
# Two things, and only the second needs a runtime:
#
#   HARDENING, every Debug build CMakeLists.txt makes, framework and game --
#   the desktop; Android's raymob CMake and the iOS Xcode project do not
#   include this file. Bounds-checked operator[]
#   and front()/back() in libstdc++ (_GLIBCXX_ASSERTIONS) and libc++
#   (_LIBCPP_HARDENING_MODE), and uninitialised locals filled with a pattern
#   that crashes instead of a zero that happens to work
#   (-ftrivial-auto-var-init=pattern, where the compiler has it: gcc 12+,
#   clang). _FORTIFY_SOURCE is not here: it needs -O1, and Debug is -O0.
#
#   SANITIZERS, [dev] sanitize in raylib_multiplatform.toml: "address" and
#   "undefined". The framework lists both, so its Debug builds always have them;
#   a game turns them on. RMP_SANITIZE=OFF switches them off for one build
#   directory, to measure what they cost:
#
#       cmake --preset debug -DRMP_SANITIZE=OFF
#
# Whether a compiler can give them is decided by RUNNING a sanitized program,
# not by finding a flag: Ubuntu's clang accepts -fsanitize=address and then has
# no libclang_rt.asan to link, and a runtime can link and still refuse to
# start. A sanitizer the probe cannot run is a WARNING and a build without it
# -- a machine condition, like the [dev] linker falling back -- unless
# RMP_REQUIRE_SANITIZERS=1 is in the environment, which CI sets: there it is a
# FATAL_ERROR, because a gate that quietly stopped instrumenting is a gate
# that passes by not looking.
#
# Never Web, Android or iOS: the web preset is a release, and Android and iOS
# build through their own projects, which never read [dev].

include("${CMAKE_CURRENT_LIST_DIR}/degraded.cmake")

option(RMP_SANITIZE "Instrument this Debug build with [dev] sanitize (OFF to measure without)" ON)

include(CheckCCompilerFlag)
include(CheckCXXCompilerFlag)

# --- hardening ---------------------------------------------------------------
# Unset first, as everywhere in this project: a cached "yes" from another
# compiler is exactly what would hide a flag that went away.
unset(RMP_C_AUTO_VAR_INIT CACHE)
unset(RMP_CXX_AUTO_VAR_INIT CACHE)
set(CMAKE_REQUIRED_QUIET ON)
check_c_compiler_flag(-ftrivial-auto-var-init=pattern RMP_C_AUTO_VAR_INIT)
check_cxx_compiler_flag(-ftrivial-auto-var-init=pattern RMP_CXX_AUTO_VAR_INIT)
unset(CMAKE_REQUIRED_QUIET)
set(RMP_AUTO_VAR_INIT_C ${RMP_C_AUTO_VAR_INIT})
set(RMP_AUTO_VAR_INIT_CXX ${RMP_CXX_AUTO_VAR_INIT})
unset(RMP_C_AUTO_VAR_INIT CACHE)
unset(RMP_CXX_AUTO_VAR_INIT CACHE)

# --- sanitizers --------------------------------------------------------------
# Linked into every executable that is instrumented: the default options of
# each runtime, and the LeakSanitizer suppressions for the system's libraries.
# In C, so that a plain C game gets it too. It has to be an object of the
# executable and not of librmp.a: the runtimes declare these functions weak,
# and an archive member nothing else references is never pulled in.
set(RMP_SANITIZER_HOOKS "${CMAKE_CURRENT_LIST_DIR}/sanitizer_hooks.c")
# Third-party code only, each line with its reason: see the file.
set(RMP_SANITIZE_IGNORELIST "${CMAKE_CURRENT_LIST_DIR}/sanitize_ignore.txt")

set(RMP_SANITIZE_WANTED "")
set(RMP_SANITIZE_APPLIED "")
set(RMP_SANITIZE_COMPILE_FLAGS "")
set(RMP_SANITIZE_LINK_FLAGS "")
if(DEFINED RMP_DEV_SANITIZE AND RMP_SANITIZE AND NOT (EMSCRIPTEN OR ANDROID OR IOS))
  set(RMP_SANITIZE_WANTED ${RMP_DEV_SANITIZE})
endif()
if(DEFINED RMP_DEV_SANITIZE AND RMP_DEV_SANITIZE AND NOT RMP_SANITIZE)
  message(STATUS "=== SANITIZERS: off for this build directory (RMP_SANITIZE=OFF) ===")
endif()

# BEGIN flags documented on rmp-docs framework/security.html
# The flags for one list of sanitizers, by compiler. OUT_COMPILE and OUT_LINK
# are set in the caller's scope; both empty means "this compiler has none".
function(_rmp_sanitize_flags names out_compile out_link)
  set(_compile "")
  set(_link "")
  if(MSVC)
    # MSVC's /fsanitize takes address and nothing else (configure.py refuses
    # undefined with msvc). /INCREMENTAL is incompatible with it.
    if("address" IN_LIST names)
      set(_compile /fsanitize=address)
      set(_link /INCREMENTAL:NO)
    endif()
  elseif(CMAKE_CXX_COMPILER_ID STREQUAL "GNU" OR CMAKE_C_COMPILER_ID STREQUAL "GNU")
    set(_list ${names})
    # float-cast-overflow by name: clang counts it in "undefined", gcc does
    # not, and a float cast to an int it does not fit is exactly the UB the
    # LDtk reader had.
    if("undefined" IN_LIST names)
      list(APPEND _list float-cast-overflow)
    endif()
    list(JOIN _list "," _joined)
    set(_compile -fsanitize=${_joined} -fno-sanitize-recover=all -fno-omit-frame-pointer)
    set(_link -fsanitize=${_joined})
  elseif(CMAKE_CXX_COMPILER_ID MATCHES "Clang" OR CMAKE_C_COMPILER_ID MATCHES "Clang")
    list(JOIN names "," _joined)
    set(_compile -fsanitize=${_joined} -fno-sanitize-recover=all -fno-omit-frame-pointer
                 "-fsanitize-ignorelist=${RMP_SANITIZE_IGNORELIST}")
    set(_link -fsanitize=${_joined})
  endif()
  # A UBSan runtime without its C++ half: see RMP_SANITIZE_NO_VPTR below.
  if(RMP_SANITIZE_NO_VPTR AND "undefined" IN_LIST names AND NOT MSVC)
    list(APPEND _compile -fno-sanitize=vptr)
    list(APPEND _link -fno-sanitize=vptr)
  endif()
  set(${out_compile} "${_compile}" PARENT_SCOPE)
  set(${out_link} "${_link}" PARENT_SCOPE)
endfunction()

# Every Debug target: the hardening, then the sanitizers that ran -- which the
# probe below has decided by the time rmp_apply_compile_flags() calls this. It
# is called there and never at directory scope, so it reaches exactly what that
# function reaches -- and rres_pack, a host tool that rmp pack runs, is not one
# of them.
function(rmp_apply_debug_checks target)
  target_compile_definitions(${target} PRIVATE
    $<$<COMPILE_LANGUAGE:CXX>:_GLIBCXX_ASSERTIONS>
    $<$<COMPILE_LANGUAGE:CXX>:_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_EXTENSIVE>)
  if(RMP_AUTO_VAR_INIT_C)
    target_compile_options(${target} PRIVATE $<$<COMPILE_LANGUAGE:C>:-ftrivial-auto-var-init=pattern>)
  endif()
  if(RMP_AUTO_VAR_INIT_CXX)
    target_compile_options(${target} PRIVATE $<$<COMPILE_LANGUAGE:CXX>:-ftrivial-auto-var-init=pattern>)
  endif()

  get_target_property(_type ${target} TYPE)
  # The hooks go into every executable whenever sanitizers were asked for,
  # applied or not: without a runtime they are four functions nobody calls,
  # and with them the file always has a compile command for clang-tidy.
  if(RMP_SANITIZE_WANTED AND _type STREQUAL "EXECUTABLE")
    target_sources(${target} PRIVATE "${RMP_SANITIZER_HOOKS}")
  endif()
  if(NOT RMP_SANITIZE_APPLIED)
    return()
  endif()
  if(CMAKE_C_COMPILER_ID STREQUAL "TinyCC")
    # tcc has no sanitizers ([dev] c_compiler): the C++ is instrumented, the C
    # tcc compiles is not, and links with the same runtime.
    foreach(_flag IN LISTS RMP_SANITIZE_COMPILE_FLAGS)
      target_compile_options(${target} PRIVATE $<$<COMPILE_LANGUAGE:CXX>:${_flag}>)
    endforeach()
  else()
    target_compile_options(${target} PRIVATE ${RMP_SANITIZE_COMPILE_FLAGS})
  endif()
  # What the code can ask: RMP_SANITIZE for "any", and one per sanitizer.
  # tests/sanitize_test.cpp holds them to what the compiler itself says.
  target_compile_definitions(${target} PRIVATE RMP_SANITIZE=1)
  if("address" IN_LIST RMP_SANITIZE_APPLIED)
    target_compile_definitions(${target} PRIVATE RMP_SANITIZE_ADDRESS=1)
  endif()
  if("undefined" IN_LIST RMP_SANITIZE_APPLIED)
    target_compile_definitions(${target} PRIVATE RMP_SANITIZE_UNDEFINED=1)
  endif()
  if(_type STREQUAL "EXECUTABLE")
    target_link_options(${target} PRIVATE ${RMP_SANITIZE_LINK_FLAGS})
    if(RMP_PAXCTL AND "address" IN_LIST RMP_SANITIZE_APPLIED)
      add_custom_command(TARGET ${target} POST_BUILD
        COMMAND "${RMP_PAXCTL}" +a "$<TARGET_FILE:${target}>"
        COMMENT "NetBSD: ASLR off for ${target}, or its ASan will not start (paxctl +a)"
        VERBATIM)
    endif()
  endif()
endfunction()
# END flags documented on rmp-docs framework/security.html

# Build the probe with these sanitizers, the hooks linked in like every real
# executable, and RUN it: in C++ and in C, which is what raylib is. RESULT is
# TRUE or FALSE in the caller's scope, WHY the reason when it is FALSE.
function(_rmp_sanitize_probe names result why)
  _rmp_sanitize_flags("${names}" _compile _link)
  if(NOT _compile)
    set(${result} FALSE PARENT_SCOPE)
    set(${why} "${CMAKE_CXX_COMPILER_ID} has no ${names} sanitizer this build knows how to ask for"
        PARENT_SCOPE)
    return()
  endif()
  list(JOIN _compile " " _flags)
  # A probe that RAN is remembered against everything it depended on, and a
  # configure with the same compilers, flags and hooks skips it: it costs a
  # second and a half, and `rmp test` configures four times. A probe that
  # FAILED is never remembered, so installing the runtime is seen by the next
  # configure. A remembered yes cannot hide a runtime that went away: the
  # first link of the build fails, loudly, naming it.
  file(SHA256 "${RMP_SANITIZER_HOOKS}" _hooks_hash)
  string(CONCAT _key "${CMAKE_C_COMPILER}|${CMAKE_C_COMPILER_VERSION}|${CMAKE_CXX_COMPILER}|"
         "${CMAKE_CXX_COMPILER_VERSION}|${_flags}|${_link}|${_hooks_hash}|${CMAKE_C_FLAGS}|"
         "${CMAKE_CXX_FLAGS}|${CMAKE_EXE_LINKER_FLAGS}|${CMAKE_CROSSCOMPILING}|${RMP_PAXCTL}")
  string(SHA256 _key "${_key}")
  string(MAKE_C_IDENTIFIER "RMP_SANITIZE_RAN_${names}" _remembered)
  if("${${_remembered}}" STREQUAL "${_key}")
    set(${result} TRUE PARENT_SCOPE)
    return()
  endif()
  set(_dir "${CMAKE_BINARY_DIR}/CMakeFiles/rmp_sanitize_probe")
  # The C++ probe calls a virtual function through a base, because that is
  # what UBSan's vptr check instruments, and its handler lives in the
  # runtime's C++ half -- which NetBSD 10's GCC 10.5 does not ship. A probe
  # with no polymorphic type never asked for it, said yes, and the game's
  # link failed on __ubsan_handle_dynamic_type_cache_miss_abort.
  file(WRITE "${_dir}/probe.cpp" [=[
#include <cstdio>
#include <memory>
#include <string>
#include <vector>
struct Shape {
    virtual ~Shape() = default;
    virtual int corners() const { return 0; }
};
struct Square : Shape {
    int corners() const override { return 4; }
};
static int corners_of(const Shape &shape) { return shape.corners(); }
int main() {
    std::vector<std::string> words{ "sanitizer", "probe" };
    const std::unique_ptr<Shape> shape = std::make_unique<Square>();
    std::printf("%s %s %d\n", words[0].c_str(), words[1].c_str(), corners_of(*shape));
    return words.size() == 2 && corners_of(*shape) == 4 ? 0 : 1;
}
]=])
  file(WRITE "${_dir}/probe.c" [=[
#include <stdio.h>
#include <stdlib.h>
int main(void) {
    char *word = malloc(6);
    if (!word) return 1;
    snprintf(word, 6, "probe");
    puts(word);
    free(word);
    return 0;
}
]=])
  # Against Microsoft's C runtime the build's configuration picks the runtime
  # itself -- libcmtd in Debug, libcmt otherwise -- and a try_compile with no
  # configuration links the release one: the probe ran with a runtime the
  # build then did not use, said yes, and LLVM's ASan, which has no library
  # for the debug runtime, failed the game's link instead. Only there: on every
  # other platform the configuration adds -g and changes nothing the probe asks.
  if(RMP_MSVC_ABI AND CMAKE_BUILD_TYPE)
    set(CMAKE_TRY_COMPILE_CONFIGURATION "${CMAKE_BUILD_TYPE}")
  endif()
  foreach(_lang CXX C)
    if(_lang STREQUAL "CXX")
      set(_src "${_dir}/probe.cpp")
    else()
      set(_src "${_dir}/probe.c")
    endif()
    if(CMAKE_CROSSCOMPILING)
      # Nothing here can run what it builds, so linking is the most this can know.
      try_compile(_built SOURCES "${_src}" "${RMP_SANITIZER_HOOKS}"
                  COMPILE_DEFINITIONS ${_compile}
                  LINK_OPTIONS ${_link}
                  OUTPUT_VARIABLE _out)
      set(_ran 0)
    elseif(RMP_PAXCTL AND "address" IN_LIST names)
      # NetBSD: the probe is given the same `paxctl +a` every sanitized
      # executable gets after its link (below), and only then run -- so it runs
      # what the game will, and a NetBSD whose ASan cannot start even so says no.
      set(_exe "${_dir}/probe_${_lang}")
      file(REMOVE "${_exe}")
      try_compile(_built SOURCES "${_src}" "${RMP_SANITIZER_HOOKS}"
                  COMPILE_DEFINITIONS ${_compile}
                  LINK_OPTIONS ${_link}
                  OUTPUT_VARIABLE _out
                  COPY_FILE "${_exe}")
      set(_ran 1)
      set(_run_out "")
      if(_built)
        execute_process(COMMAND "${RMP_PAXCTL}" +a "${_exe}"
                        RESULT_VARIABLE _ran OUTPUT_VARIABLE _run_out ERROR_VARIABLE _run_out)
        if(_ran EQUAL 0)
          execute_process(COMMAND "${_exe}" RESULT_VARIABLE _ran
                          OUTPUT_VARIABLE _run_out ERROR_VARIABLE _run_out)
        endif()
      endif()
    else()
      try_run(_ran _built SOURCES "${_src}" "${RMP_SANITIZER_HOOKS}"
              COMPILE_DEFINITIONS ${_compile}
              LINK_OPTIONS ${_link}
              COMPILE_OUTPUT_VARIABLE _out
              RUN_OUTPUT_VARIABLE _run_out)
    endif()
    if(NOT _built)
      string(REGEX MATCHALL "[^\n]*(error|cannot find|not found|undefined reference)[^\n]*"
             _errors "${_out}")
      list(SUBLIST _errors 0 3 _errors)
      list(JOIN _errors "\n      " _errors)
      set(${result} FALSE PARENT_SCOPE)
      set(${why} "a ${_lang} program with ${_flags} does not build:\n      ${_errors}" PARENT_SCOPE)
      return()
    endif()
    if(NOT _ran EQUAL 0)
      string(STRIP "${_run_out}" _run_out)
      set(${result} FALSE PARENT_SCOPE)
      set(${why} "a ${_lang} program with ${_flags} builds and does not run (exit ${_ran}):\n      ${_run_out}"
          PARENT_SCOPE)
      return()
    endif()
  endforeach()
  set(${_remembered} "${_key}" CACHE INTERNAL "what the sanitizer probe for ${names} ran with")
  set(${result} TRUE PARENT_SCOPE)
endfunction()

# NetBSD gives a program ASLR unless its ELF note says otherwise, and its ASan
# will not start in a process that has it: "This sanitizer is not compatible
# with enabled ASLR ... run paxctl +a". The framework's Debug build linked and
# then died at boot in the NetBSD VM. paxctl writes that note: every sanitized
# executable gets `paxctl +a` after its link (rmp_apply_debug_checks), and the
# probe gets it before it runs. A NetBSD without paxctl does not get ASan.
set(RMP_PAXCTL "")
if(CMAKE_SYSTEM_NAME STREQUAL "NetBSD" AND NOT CMAKE_CROSSCOMPILING)
  find_program(RMP_PAXCTL_PROGRAM paxctl PATHS /usr/sbin /sbin)
  if(RMP_PAXCTL_PROGRAM)
    set(RMP_PAXCTL "${RMP_PAXCTL_PROGRAM}")
  endif()
endif()

if(RMP_SANITIZE_WANTED)
  if(MSVC)
    # /RTC is incompatible with /fsanitize=address, and CMake puts /RTC1 in
    # every Debug configuration. Before the probe, which inherits these.
    foreach(_lang C CXX)
      string(REGEX REPLACE "/RTC[1csu]+" "" CMAKE_${_lang}_FLAGS_DEBUG "${CMAKE_${_lang}_FLAGS_DEBUG}")
    endforeach()
  endif()
  _rmp_sanitize_probe("${RMP_SANITIZE_WANTED}" _ok _why)
  # UBSan whose runtime has no C++ half (NetBSD 10's GCC 10.5): every check
  # but vptr still runs, so it is kept without vptr rather than dropped whole.
  set(RMP_SANITIZE_NO_VPTR OFF)
  if(NOT _ok AND "undefined" IN_LIST RMP_SANITIZE_WANTED AND NOT MSVC)
    set(RMP_SANITIZE_NO_VPTR ON)
    _rmp_sanitize_probe("${RMP_SANITIZE_WANTED}" _ok _why_without)
    if(_ok)
      string(CONCAT _vptr_message
        "[dev] sanitize: UBSan runs WITHOUT its vptr check here -- ${CMAKE_CXX_COMPILER_ID} "
        "${CMAKE_CXX_COMPILER_VERSION}'s runtime has no C++ half:\n      ${_why}\n"
        "  Every other check of address and undefined runs.")
      rmp_degraded("sanitizer" "${_vptr_message}")
    else()
      set(RMP_SANITIZE_NO_VPTR OFF)
    endif()
  endif()
  if(_ok)
    set(RMP_SANITIZE_APPLIED ${RMP_SANITIZE_WANTED})
  else()
    # All of them did not run together: keep each one that runs on its own.
    set(_reasons "${_why}")
    list(LENGTH RMP_SANITIZE_WANTED _count)
    if(_count GREATER 1)
      foreach(_one ${RMP_SANITIZE_WANTED})
        _rmp_sanitize_probe("${_one}" _one_ok _one_why)
        if(_one_ok)
          list(APPEND RMP_SANITIZE_APPLIED ${_one})
        endif()
      endforeach()
    endif()
  endif()
  set(_missing ${RMP_SANITIZE_WANTED})
  if(RMP_SANITIZE_APPLIED)
    list(REMOVE_ITEM _missing ${RMP_SANITIZE_APPLIED})
  endif()
  if(_missing)
    list(JOIN _missing ", " _missing_text)
    # string(CONCAT), not a list: a ; in the text or in a probe's output
    # would split the message into pieces and print them run together.
    string(CONCAT _message
      "[dev] sanitize asks for ${_missing_text}, and ${CMAKE_CXX_COMPILER_ID} "
      "${CMAKE_CXX_COMPILER_VERSION} (${CMAKE_CXX_COMPILER}) cannot run it here:\n"
      "      ${_reasons}\n"
      "  This Debug build goes on without it. To get it: on Linux with clang, install "
      "compiler-rt (libclang-rt-<N>-dev on Debian and Ubuntu, compiler-rt on Arch and "
      "Fedora), or use [dev] compiler = \"gcc\", whose libasan and libubsan most "
      "distributions ship; on Windows with clang, a program that builds and does not "
      "run (0xc0000135) did not find ASan's DLL, which LLVM keeps in "
      "lib/clang/<N>/lib/windows and not on PATH; or set [dev] sanitize = [] to stop "
      "being told.")
    if("$ENV{RMP_REQUIRE_SANITIZERS}" STREQUAL "1")
      message(FATAL_ERROR "${_message}\n  RMP_REQUIRE_SANITIZERS=1 is set, so a build "
        "without them is refused: CI sets it where the build is a gate.")
    else()
      rmp_degraded("sanitizer" "${_message}")
    endif()
  endif()
  if(RMP_SANITIZE_APPLIED)
    _rmp_sanitize_flags("${RMP_SANITIZE_APPLIED}" RMP_SANITIZE_COMPILE_FLAGS RMP_SANITIZE_LINK_FLAGS)
    list(JOIN RMP_SANITIZE_APPLIED ", " _applied_text)
    message(STATUS "=== SANITIZERS: ${_applied_text} ===")
  endif()
endif()
