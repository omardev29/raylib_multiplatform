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
#   SANITIZERS, [dev] sanitize in rmp.toml: "address" and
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
set(RMP_SANITIZE_RUNTIME_DLL "")
set(RMP_SANITIZE_COMPILE_FLAGS "")
set(RMP_SANITIZE_LINK_FLAGS "")
if(DEFINED RMP_DEV_SANITIZE AND RMP_SANITIZE AND NOT (EMSCRIPTEN OR ANDROID OR IOS))
  set(RMP_SANITIZE_WANTED ${RMP_DEV_SANITIZE})
endif()
if(DEFINED RMP_DEV_SANITIZE AND RMP_DEV_SANITIZE AND NOT RMP_SANITIZE)
  message(STATUS "=== SANITIZERS: off for this build directory (RMP_SANITIZE=OFF) ===")
endif()
# "valgrind" is not a flag of the compiler (Omar, 2026-12-11): the build is
# left as it is by it, and rmp starts what it made under memcheck
# (tools/rmp.py, tools/examples_build.sh). Out of what the compiler is asked
# about, and said to the code as RMP_SANITIZE_VALGRIND alone: RMP_SANITIZE
# means a sanitizer's runtime is linked, and src/rmp/app/console.cpp calls it.
set(RMP_SANITIZE_VALGRIND OFF)
if("valgrind" IN_LIST RMP_SANITIZE_WANTED)
  list(REMOVE_ITEM RMP_SANITIZE_WANTED "valgrind")
  set(RMP_SANITIZE_VALGRIND ON)
  message(STATUS "=== SANITIZERS: valgrind, around every Debug program rmp starts ===")
endif()

# --- clang for Microsoft's ABI ------------------------------------------------
# LLVM's sanitizers against Microsoft's runtime, by either driver: clang-cl, or
# clang++ for x86_64-pc-windows-msvc ([dev] compiler = "clang-cl" or "clang" on
# Windows). Three things they need that cl's /fsanitize does not, each found by
# the canary's Windows jobs, where both went without ASan in silence:
#   - the release C runtime. clang-cl refuses /MTd with -fsanitize=address
#     ("invalid argument '/MTd' not allowed with '-fsanitize=address'"), and
#     LLVM's ASan has no library for the debug runtime, so a Debug build that
#     is sanitized links libcmt (/MT) -- set before the probe, which runs with
#     it, and put back when no sanitizer could be had;
#   - with clang-cl, its runtime libraries named to the linker. CMake links
#     clang-cl's objects with lld-link or link.exe itself, and only the driver,
#     when it links, adds them -- which ones and how (-wholearchive:,
#     -include:) changes between LLVM releases (18 links ASan statically under
#     /MT, 20 and later its DLL), so the driver is asked: the link line it
#     would run for a sanitized program (-###), kept to what is the runtime's;
#   - ASan's DLL, which LLVM keeps in lib/clang/<N>/lib/windows, on nobody's
#     PATH -- where Visual Studio's own DLL of the same name often is, built
#     for another ASan (0xc0000135 without it, 0xc0000139 with the wrong one).
#     It is copied next to every sanitized executable, and next to the probe.
set(RMP_SANITIZE_WINDOWS_CLANG OFF)
set(RMP_SANITIZE_CLANG_CL OFF)
if(RMP_MSVC_ABI AND CMAKE_CXX_COMPILER_ID STREQUAL "Clang")
  set(RMP_SANITIZE_WINDOWS_CLANG ON)
  if(MSVC)
    set(RMP_SANITIZE_CLANG_CL ON)
  endif()
endif()

# What a link line of clang's (one line of -### output) says about its
# sanitizer runtime: OUT_LINK, the options that name it (the clang_rt
# libraries, -wholearchive: and -include: of them), and OUT_DLL, ASan's DLL
# beside its import library when that is linked and the file is there.
function(_rmp_runtime_of_link_line line out_link out_dll)
  separate_arguments(_args UNIX_COMMAND "${line}")
  set(_link "")
  set(_dll "")
  foreach(_arg IN LISTS _args)
    if(_arg MATCHES "clang_rt[.]" OR _arg MATCHES "^[-/][iI][nN][cC][lL][uU][dD][eE]:")
      list(APPEND _link "${_arg}")
    endif()
    # The import library itself, not an option that names it (-wholearchive:):
    # its DLL beside it, by its own name (clang_rt.asan_dynamic-x86_64.dll) or,
    # in a per-target runtime folder, the one ASan DLL there is.
    if(_arg MATCHES "clang_rt[.]asan_dynamic(-[^/\\]*)?[.]lib$"
       AND NOT _arg MATCHES "^[-/][A-Za-z_]+:")
      string(REGEX REPLACE "[.]lib$" ".dll" _candidate "${_arg}")
      file(TO_CMAKE_PATH "${_candidate}" _candidate)
      if(NOT EXISTS "${_candidate}")
        get_filename_component(_folder "${_candidate}" DIRECTORY)
        file(GLOB _candidate "${_folder}/clang_rt.asan_dynamic*.dll")
        list(LENGTH _candidate _count)
        if(NOT _count EQUAL 1)
          set(_candidate "")
        endif()
      endif()
      if(_candidate AND EXISTS "${_candidate}")
        set(_dll "${_candidate}")
      endif()
    endif()
  endforeach()
  set(${out_link} "${_link}" PARENT_SCOPE)
  set(${out_dll} "${_dll}" PARENT_SCOPE)
endfunction()

# The driver's own answer for NAMES: what it would link (OUT_LINK) and the DLL
# a sanitized executable loads (RMP_SANITIZE_RUNTIME_DLL, in the caller's
# scope). -### runs nothing, so the object it is handed need not be one.
function(_rmp_windows_clang_link names out_link)
  set(_ask "${CMAKE_BINARY_DIR}/CMakeFiles/rmp_sanitize_probe/ask.obj")
  file(WRITE "${_ask}" "")
  list(JOIN names "," _joined)
  set(_cmd "${CMAKE_CXX_COMPILER}")
  if(CMAKE_CXX_COMPILER_TARGET)
    list(APPEND _cmd "--target=${CMAKE_CXX_COMPILER_TARGET}")
  endif()
  if(RMP_SANITIZE_CLANG_CL)
    list(APPEND _cmd /MT)
  endif()
  # "-###" quoted: unquoted, CMake reads # as a comment, and the driver was
  # asked to link instead of to say how (WindowsClangRuntimeTest).
  execute_process(COMMAND ${_cmd} -fuse-ld=lld -fsanitize=${_joined} "${_ask}" "-###"
                  OUTPUT_VARIABLE _said ERROR_VARIABLE _said RESULT_VARIABLE _code)
  set(_line "")
  string(REPLACE "\n" ";" _lines "${_said}")
  foreach(_one IN LISTS _lines)
    if(_one MATCHES "lld-link|link[.]exe")
      set(_line "${_one}")
    endif()
  endforeach()
  _rmp_runtime_of_link_line("${_line}" _link _dll)
  set(${out_link} "${_link}" PARENT_SCOPE)
  set(RMP_SANITIZE_RUNTIME_DLL "${_dll}" PARENT_SCOPE)
endfunction()

# ASan's DLL beside TARGET's executable, the one it was linked for.
function(_rmp_runtime_dll_beside target)
  add_custom_command(TARGET ${target} POST_BUILD
    COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${RMP_SANITIZE_RUNTIME_DLL}"
            "$<TARGET_FILE_DIR:${target}>"
    COMMENT "Windows: LLVM's ASan runtime beside ${target}, the one it was linked for"
    VERBATIM)
endfunction()

# BEGIN flags documented on rmp-docs framework/security.html
# The flags for one list of sanitizers, by compiler. OUT_COMPILE and OUT_LINK
# are set in the caller's scope; both empty means "this compiler has none".
function(_rmp_sanitize_flags names out_compile out_link)
  set(_compile "")
  set(_link "")
  set(RMP_SANITIZE_RUNTIME_DLL "")
  if(RMP_SANITIZE_CLANG_CL)
    # clang-cl: LLVM's sanitizers through cl's command line. What only the
    # clang driver reads goes through /clang:, and the runtime libraries are
    # handed to the linker, which CMake runs itself (_rmp_windows_clang_link).
    list(JOIN names "," _joined)
    set(_compile -fsanitize=${_joined} /clang:-fno-sanitize-recover=all /Oy-
                 "/clang:-fsanitize-ignorelist=${RMP_SANITIZE_IGNORELIST}")
    _rmp_windows_clang_link("${names}" _runtime)
    set(_link /INCREMENTAL:NO ${_runtime})
  elseif(MSVC)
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
    if(RMP_SANITIZE_WINDOWS_CLANG)
      # clang++ for Microsoft's ABI links through its driver, which names the
      # runtime itself: only the DLL is asked for.
      _rmp_windows_clang_link("${names}" _unused)
    endif()
  endif()
  # A UBSan runtime without its C++ half: see RMP_SANITIZE_NO_VPTR below.
  if(RMP_SANITIZE_NO_VPTR AND "undefined" IN_LIST names AND NOT MSVC)
    list(APPEND _compile -fno-sanitize=vptr)
    list(APPEND _link -fno-sanitize=vptr)
  endif()
  set(${out_compile} "${_compile}" PARENT_SCOPE)
  set(${out_link} "${_link}" PARENT_SCOPE)
  set(RMP_SANITIZE_RUNTIME_DLL "${RMP_SANITIZE_RUNTIME_DLL}" PARENT_SCOPE)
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
  if(RMP_SANITIZE_VALGRIND)
    target_compile_definitions(${target} PRIVATE RMP_SANITIZE_VALGRIND=1)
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
  if("thread" IN_LIST RMP_SANITIZE_APPLIED)
    target_compile_definitions(${target} PRIVATE RMP_SANITIZE_THREAD=1)
  endif()
  if(_type STREQUAL "EXECUTABLE")
    target_link_options(${target} PRIVATE ${RMP_SANITIZE_LINK_FLAGS})
    if(RMP_PAXCTL AND "address" IN_LIST RMP_SANITIZE_APPLIED)
      add_custom_command(TARGET ${target} POST_BUILD
        COMMAND "${RMP_PAXCTL}" +a "$<TARGET_FILE:${target}>"
        COMMENT "NetBSD: ASLR off for ${target}, or its ASan will not start (paxctl +a)"
        VERBATIM)
    endif()
    if(RMP_SANITIZE_RUNTIME_DLL)
      _rmp_runtime_dll_beside(${target})
    endif()
  endif()
endfunction()
# END flags documented on rmp-docs framework/security.html

# Build the probe with these sanitizers, the hooks linked in like every real
# executable, and RUN it: in C++ and in C, which is what raylib is. RESULT is
# TRUE or FALSE in the caller's scope, WHY the reason when it is FALSE.
function(_rmp_sanitize_probe names result why)
  _rmp_sanitize_flags("${names}" _compile _link)
  set(_dll "${RMP_SANITIZE_RUNTIME_DLL}")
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
         "${CMAKE_CXX_FLAGS}|${CMAKE_EXE_LINKER_FLAGS}|${CMAKE_CROSSCOMPILING}|${RMP_PAXCTL}|"
         "${CMAKE_MSVC_RUNTIME_LIBRARY}|${_dll}")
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
    elseif((RMP_PAXCTL OR _dll) AND "address" IN_LIST names)
      # Prepared as every sanitized executable is after its link (below), and
      # only then run -- so it runs what the game will, and says no when even
      # that cannot start. NetBSD: `paxctl +a`. Windows with clang: LLVM's
      # ASan DLL beside it.
      set(_exe "${_dir}/probe_${_lang}${CMAKE_EXECUTABLE_SUFFIX}")
      file(REMOVE "${_exe}")
      try_compile(_built SOURCES "${_src}" "${RMP_SANITIZER_HOOKS}"
                  COMPILE_DEFINITIONS ${_compile}
                  LINK_OPTIONS ${_link}
                  OUTPUT_VARIABLE _out
                  COPY_FILE "${_exe}")
      set(_ran 1)
      set(_run_out "")
      if(_built)
        set(_ran 0)
        if(RMP_PAXCTL)
          execute_process(COMMAND "${RMP_PAXCTL}" +a "${_exe}"
                          RESULT_VARIABLE _ran OUTPUT_VARIABLE _run_out ERROR_VARIABLE _run_out)
        endif()
        if(_dll)
          file(COPY "${_dll}" DESTINATION "${_dir}")
        endif()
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
  # LLVM's sanitizers want the release C runtime (above): the probe runs with
  # it, and the build keeps it only if one of them could be had.
  if(RMP_SANITIZE_WINDOWS_CLANG)
    set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded")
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
      "run (0xc0000135, or 0xc0000139 for another ASan's DLL) found no ASan DLL of its "
      "own in its lib/clang/<N>/lib/windows, which is where it is copied from -- LLVM's "
      "installer has it, and Visual Studio's \"C++ Clang tools\"; or set "
      "[dev] sanitize = [] to stop being told.")
    if("$ENV{RMP_REQUIRE_SANITIZERS}" STREQUAL "1")
      message(FATAL_ERROR "${_message}\n  RMP_REQUIRE_SANITIZERS=1 is set, so a build "
        "without them is refused: CI sets it where the build is a gate.")
    else()
      rmp_degraded("sanitizer" "${_message}")
    endif()
  endif()
  if(RMP_SANITIZE_WINDOWS_CLANG AND NOT RMP_SANITIZE_APPLIED)
    set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
  endif()
  if(RMP_SANITIZE_APPLIED)
    _rmp_sanitize_flags("${RMP_SANITIZE_APPLIED}" RMP_SANITIZE_COMPILE_FLAGS RMP_SANITIZE_LINK_FLAGS)
    list(JOIN RMP_SANITIZE_APPLIED ", " _applied_text)
    message(STATUS "=== SANITIZERS: ${_applied_text} ===")
  endif()
endif()
