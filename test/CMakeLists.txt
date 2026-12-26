cmake_minimum_required(VERSION 3.16)

set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

set(ENV{MSMONITOR_TOP_DIR} ${CMAKE_CURRENT_SOURCE_DIR}/..)
set(CMAKE_MODULE_PATH "$ENV{MSMONITOR_TOP_DIR}/test/cmake")

set(PACKAGE "ut" CACHE STRING "Package to build")

if(PACKAGE STREQUAL "ut")

    enable_testing()

    include(utils)
    find_package(glog MODULE REQUIRED)
    find_package(googletest MODULE REQUIRED)
    find_package(fmt MODULE REQUIRED)
    find_package(nlohmannjson MODULE REQUIRED)
    find_package(sqlite3 MODULE REQUIRED)
    find_package(boost MODULE REQUIRED)
    find_package(mockcpp MODULE REQUIRED)
    find_package(yyjson MODULE REQUIRED)

    add_subdirectory(ut/plugin/ipc_monitor)
    add_subdirectory(ut/plugin/process)

    add_subdirectory(ut/dynolog)

endif()
