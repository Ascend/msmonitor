cmake_minimum_required(VERSION 3.16)
project(IPCMonitor)

set(CMAKE_SKIP_RPATH TRUE)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

find_package(Python REQUIRED COMPONENTS Interpreter Development)

execute_process(
    COMMAND ${Python_EXECUTABLE} -c "import pybind11; print(pybind11.get_cmake_dir())"
    OUTPUT_VARIABLE PYBIND11_CMAKE_DIR
    OUTPUT_STRIP_TRAILING_WHITESPACE
    RESULT_VARIABLE PYBIND11_GET_DIR_RESULT
)

if(NOT PYBIND11_GET_DIR_RESULT EQUAL 0)
    message(FATAL_ERROR
        "pybind11 is not installed for ${Python_EXECUTABLE}. "
        "Install it with: ${Python_EXECUTABLE} -m pip install pybind11"
    )
endif()

set(pybind11_DIR "${PYBIND11_CMAKE_DIR}")
find_package(pybind11 REQUIRED)

set(CMAKE_MODULE_PATH "${CMAKE_SOURCE_DIR}/cmake")
set(ENV{PROJECT_ROOT_PATH} "${CMAKE_SOURCE_DIR}")
include(utils)
find_package(glog MODULE REQUIRED)
find_package(nlohmannjson MODULE REQUIRED)
find_package(sqlite3 MODULE REQUIRED)
set_source_files_properties(${sqlite3_SOURCES} PROPERTIES COMPILE_DEFINITIONS SQLITE_DEFAULT_MEMSTATUS=0)
find_package(libcurl MODULE REQUIRED)
find_package(snappy MODULE REQUIRED)
find_package(yyjson MODULE REQUIRED)

include_directories(
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/utils
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/metric
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/mspti_monitor
    ${CMAKE_CURRENT_SOURCE_DIR}/third_party/securec/include
)

file(GLOB_RECURSE IPC_SOURCES
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/*.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/dcmi/*.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/metric/*.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/mspti_monitor/*.cpp
)

file(GLOB_RECURSE SECUREC_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/third_party/securec/src/*.c)
# The process trace library supplies the shared DB schema implementation.
list(REMOVE_ITEM IPC_SOURCES "${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/db/DataBase.cpp")
# The IPC server is only used by the CLI extension.
list(REMOVE_ITEM IPC_SOURCES "${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/NpuIpcServer.cpp")

set(SOURCES
    bindings.cpp
    ${IPC_SOURCES}
    ${SECUREC_SOURCES}
    ${sqlite3_SOURCES}
    ${yyjson_SOURCES}
)

set(MSMONITOR_COMPILE_OPTIONS
    -fPIC
    -fstack-protector-all
    -ftrapv
)

set(MSMONITOR_LINK_OPTIONS
    -Wl,-z,relro,-z,now,-z,noexecstack
    -Wl,--exclude-libs,libcurl.a:libsnappy.a:libssl.a:libcrypto.a
    -s
)

add_library(IPCMonitor MODULE ${SOURCES})

set_target_properties(IPCMonitor
    PROPERTIES
    OUTPUT_NAME IPCMonitor_C
    LIBRARY_OUTPUT_DIRECTORY ${CMAKE_INSTALL_PREFIX}/IPCMonitor/lib64
    PREFIX  ""
)

target_link_libraries(IPCMonitor PRIVATE
    pybind11::module
    pthread
    dl
    ${glog_LIBRARIES}
    ${CMAKE_CURRENT_SOURCE_DIR}/stub/libmspti.so
    msmonitor_process
)

target_compile_options(IPCMonitor PRIVATE ${MSMONITOR_COMPILE_OPTIONS})

target_link_options(IPCMonitor PRIVATE ${MSMONITOR_LINK_OPTIONS})

set(CMAKE_C_FLAGS_DEBUG "${CMAKE_C_FLAGS_DEBUG} -O0 -g")
set(CMAKE_CXX_FLAGS_DEBUG "${CMAKE_CXX_FLAGS_DEBUG} -O0 -g")
set(CMAKE_EXE_LINKER_FLAGS_DEBUG "${CMAKE_EXE_LINKER_FLAGS_DEBUG} -O0 -g")

set(CMAKE_CXX_FLAGS_RELEASE "${CMAKE_CXX_FLAGS_RELEASE} -D_FORTIFY_SOURCE=2 -O2")
set(CMAKE_C_FLAGS_RELEASE "${CMAKE_C_FLAGS_RELEASE} -D_FORTIFY_SOURCE=2 -O2")

# Include the complete process runtime in the CLI native extension.
set(MSMONITOR_BUILD_PROCESS_RUNNER ON)
add_subdirectory(process)

# CLI-only extension: IPC server and data processing, without the mspti dependency.
add_library(msmonitor_cli_C MODULE
    bindings_cli.cpp
    bindings_output.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/NpuIpcServer.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/utils/utils.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/ipc_monitor/dcmi/DcmiApiLoader.cpp
    ${SECUREC_SOURCES}
    ${sqlite3_SOURCES}
)

set_target_properties(msmonitor_cli_C
    PROPERTIES
    OUTPUT_NAME msmonitor_cli_C
    LIBRARY_OUTPUT_DIRECTORY ${CMAKE_INSTALL_PREFIX}/msmonitor_cli
    PREFIX  ""
)

target_link_libraries(msmonitor_cli_C PRIVATE
    pybind11::module
    pthread
    dl
    ${glog_LIBRARIES}
    msmonitor_process
)

target_compile_options(msmonitor_cli_C PRIVATE ${MSMONITOR_COMPILE_OPTIONS})

target_link_options(msmonitor_cli_C PRIVATE ${MSMONITOR_LINK_OPTIONS})

add_custom_command(
    TARGET IPCMonitor POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E copy_directory
    ${CMAKE_INSTALL_PREFIX}/IPCMonitor/lib64
    ${CMAKE_INSTALL_PREFIX}/msmonitor/lib64
    COMMENT "Copying IPCMonitor_C.so to msmonitor/lib64"
)
