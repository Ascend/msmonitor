if(NOT TARGET snappy)
    include("${CMAKE_CURRENT_LIST_DIR}/utils.cmake")

    function(msmonitor_build_snappy)
        set(source_dir "${CMAKE_CURRENT_BINARY_DIR}/_deps/snappy-1.2.2")
        download_opensource_pkg(snappy DOWNLOAD_PATH "${source_dir}"
            GIT_TAG 1.2.2 GIT_COMMIT 6af9287fbdb913f0794d0148c6aa43b58e63c8e3)

        # Allow the parent to set options with Snappy's older CMake policy version.
        set(CMAKE_POLICY_DEFAULT_CMP0077 NEW)
        set(CMAKE_POSITION_INDEPENDENT_CODE ON)
        set(BUILD_SHARED_LIBS OFF)
        set(SNAPPY_BUILD_TESTS OFF)
        set(SNAPPY_BUILD_BENCHMARKS OFF)
        set(SNAPPY_INSTALL OFF)
        add_subdirectory("${source_dir}/snappy" "${source_dir}/build" EXCLUDE_FROM_ALL)
    endfunction()

    msmonitor_build_snappy()
endif()
set(snappy_FOUND TRUE)
