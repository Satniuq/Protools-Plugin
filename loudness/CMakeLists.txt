cmake_minimum_required(VERSION 3.25)
project(ProToolsLoudnessProbe VERSION 0.1.0 LANGUAGES C CXX)

if(NOT WIN32)
    message(FATAL_ERROR "The loudness probe currently targets Windows.")
endif()

set(VST3_SDK_ROOT "" CACHE PATH "Steinberg VST3 SDK checkout with submodules")
set(EBUR128_ROOT "" CACHE PATH "libebur128 source checkout")
if(NOT EXISTS "${VST3_SDK_ROOT}/CMakeLists.txt" OR
   NOT EXISTS "${EBUR128_ROOT}/ebur128/ebur128.c")
    message(FATAL_ERROR "Set VST3_SDK_ROOT and EBUR128_ROOT to the SDK checkouts.")
endif()

set(SMTG_ENABLE_VSTGUI_SUPPORT OFF CACHE BOOL "" FORCE)
set(SMTG_ENABLE_VST3_PLUGIN_EXAMPLES OFF CACHE BOOL "" FORCE)
set(SMTG_ENABLE_VST3_HOSTING_EXAMPLES ON CACHE BOOL "" FORCE)
set(SMTG_CREATE_PLUGIN_LINK OFF CACHE BOOL "" FORCE)
add_subdirectory("${VST3_SDK_ROOT}" vst3sdk EXCLUDE_FROM_ALL)
set(public_sdk_SOURCE_DIR "${VST3_SDK_ROOT}/public.sdk")

add_library(ebur128_meter STATIC "${EBUR128_ROOT}/ebur128/ebur128.c")
target_include_directories(ebur128_meter PUBLIC "${EBUR128_ROOT}/ebur128")
if(MSVC)
    target_include_directories(ebur128_meter SYSTEM PRIVATE "${EBUR128_ROOT}/ebur128/queue")
    target_compile_definitions(ebur128_meter PRIVATE _USE_MATH_DEFINES _CRT_SECURE_NO_WARNINGS)
endif()

smtg_add_vst3plugin(ProToolsLoudnessProbe vst3_probe.cpp)
if(SMTG_CREATE_BUNDLE_FOR_WINDOWS AND NOT CMAKE_CONFIGURATION_TYPES)
    get_target_property(probe_bundle ProToolsLoudnessProbe SMTG_PLUGIN_PACKAGE_PATH)
    get_target_property(probe_arch ProToolsLoudnessProbe SMTG_WIN_ARCHITECTURE_NAME)
    set_target_properties(ProToolsLoudnessProbe PROPERTIES
        LIBRARY_OUTPUT_DIRECTORY "${probe_bundle}/Contents/${probe_arch}")
endif()
target_compile_features(ProToolsLoudnessProbe PRIVATE cxx_std_17)
target_compile_definitions(ProToolsLoudnessProbe PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN)
target_link_libraries(ProToolsLoudnessProbe PRIVATE sdk ebur128_meter)

add_executable(probe_smoke EXCLUDE_FROM_ALL probe_smoke.cpp
    "${public_sdk_SOURCE_DIR}/source/vst/hosting/module_win32.cpp")
target_compile_features(probe_smoke PRIVATE cxx_std_17)
target_compile_definitions(probe_smoke PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN)
target_link_libraries(probe_smoke PRIVATE sdk_hosting ebur128_meter)
