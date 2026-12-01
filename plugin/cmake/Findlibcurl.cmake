if(NOT TARGET CURL::libcurl)
    include("${CMAKE_CURRENT_LIST_DIR}/utils.cmake")

    function(msmonitor_build_libcurl)
        set(source_dir "${CMAKE_CURRENT_BINARY_DIR}/_deps/curl-8.23.0")
        download_opensource_pkg(libcurl DOWNLOAD_PATH "${source_dir}"
            GIT_TAG curl-8_23_0 GIT_COMMIT 3163ec065643ba20709f190111f42c3e1fe95273)

        if(NOT OPENSSL_ROOT_DIR)
            if(DEFINED ENV{DEPS_PREFIX})
                set(OPENSSL_ROOT_DIR "$ENV{DEPS_PREFIX}")
            elseif(IS_DIRECTORY "/opt/gcc11-glibc2.17-deps")
                set(OPENSSL_ROOT_DIR "/opt/gcc11-glibc2.17-deps")
            endif()
        endif()
        set(OPENSSL_USE_STATIC_LIBS ON)
        set(CURL_USE_OPENSSL ON)
        set(CURL_CA_FALLBACK ON)
        set(CMAKE_POSITION_INDEPENDENT_CODE ON)
        set(BUILD_STATIC_LIBS ON)
        set(CURL_DISABLE_INSTALL ON)
        # Build the library without command-line tools or optional dependencies.
        foreach(option IN ITEMS BUILD_SHARED_LIBS BUILD_TESTING BUILD_EXAMPLES BUILD_CURL_EXE
                BUILD_LIBCURL_DOCS BUILD_MISC_DOCS CURL_USE_LIBPSL CURL_USE_LIBSSH2 USE_LIBIDN2
                USE_NGHTTP2 CURL_ZLIB CURL_BROTLI CURL_ZSTD)
            set(${option} OFF)
        endforeach()
        set(CURL_DISABLE_LDAP ON)
        add_subdirectory("${source_dir}/curl" "${source_dir}/build" EXCLUDE_FROM_ALL)
    endfunction()

    msmonitor_build_libcurl()
endif()
set(libcurl_FOUND TRUE)
