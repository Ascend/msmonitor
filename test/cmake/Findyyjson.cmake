set(PACKAGE_VERSION 0.13.0)

set(PKG_NAME yyjson)
set(DOWNLOAD_PATH "$ENV{MSMONITOR_TOP_DIR}/test/third_party")
set(GIT_TAG "0.13.0")
set(DIR_NAME "${DOWNLOAD_PATH}/yyjson/src")

if (NOT ${PKG_NAME}_FOUND)

download_opensource_pkg(${PKG_NAME}
    GIT_TAG ${GIT_TAG}
    DOWNLOAD_PATH ${DOWNLOAD_PATH}
)

file(GLOB YYJSON_SRC "${DIR_NAME}/yyjson.c")
if (NOT YYJSON_SRC)
    message(FATAL_ERROR "Failed to get yyjson source code.")
endif()

set(${PKG_NAME}_SOURCES ${YYJSON_SRC})
include_directories(${DIR_NAME})
set(${PKG_NAME}_FOUND TRUE)

endif()
