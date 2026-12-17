cmake_minimum_required(VERSION 3.24)
project(RavenVulkanColorizer LANGUAGES CXX)
# ON: use the compiled shaders committed next to the sources (shaders/*.spv) instead of running
# glslc. For PCs where a locally built glslc cannot run (Windows without the Vulkan SDK, see
# docs/BUILD-WINDOWS.md). Keep the .spv files in step with the .comp files when shaders change.
option(RAVEN_VULKAN_PREBUILT_SHADERS "Use the committed shaders/*.spv instead of compiling them" OFF)
if(RAVEN_VULKAN_PREBUILT_SHADERS)
  find_package(Vulkan REQUIRED)
else()
  find_package(Vulkan REQUIRED COMPONENTS glslc)
endif()
find_package(OpenCV CONFIG REQUIRED COMPONENTS core imgcodecs imgproc)
add_executable(vulkan_colorizer src/main.cpp)
target_compile_features(vulkan_colorizer PRIVATE cxx_std_17)
target_compile_definitions(vulkan_colorizer PRIVATE NOMINMAX)
target_include_directories(vulkan_colorizer PRIVATE ${OpenCV_INCLUDE_DIRS})
target_link_libraries(vulkan_colorizer PRIVATE Vulkan::Vulkan ${OpenCV_LIBS})
if(MSVC)
  target_compile_options(vulkan_colorizer PRIVATE /O2 /EHsc /utf-8)
endif()
foreach(shader occlusion_zbuf colorize_consensus resolve_consensus)
  set(out "${CMAKE_CURRENT_BINARY_DIR}/${shader}.spv")
  if(RAVEN_VULKAN_PREBUILT_SHADERS)
    add_custom_command(OUTPUT "${out}" COMMAND ${CMAKE_COMMAND} -E copy
      "${CMAKE_CURRENT_SOURCE_DIR}/shaders/${shader}.spv" "${out}"
      DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/shaders/${shader}.spv" VERBATIM)
  else()
    add_custom_command(OUTPUT "${out}" COMMAND Vulkan::glslc
      "${CMAKE_CURRENT_SOURCE_DIR}/shaders/${shader}.comp" -o "${out}"
      DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/shaders/${shader}.comp" VERBATIM)
  endif()
  target_sources(vulkan_colorizer PRIVATE "${out}")
  add_custom_command(TARGET vulkan_colorizer POST_BUILD COMMAND ${CMAKE_COMMAND} -E
    make_directory "$<TARGET_FILE_DIR:vulkan_colorizer>/shaders"
    COMMAND ${CMAKE_COMMAND} -E copy_if_different "${out}" "$<TARGET_FILE_DIR:vulkan_colorizer>/shaders/${shader}.spv")
endforeach()
install(TARGETS vulkan_colorizer RUNTIME DESTINATION bin)
