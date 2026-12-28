cmake_minimum_required(VERSION 3.16)
project(fcitx5-cage-en-commit CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

find_package(Fcitx5Core REQUIRED)
find_package(Fcitx5Utils REQUIRED)
find_package(Threads REQUIRED)

add_library(libcageencommit SHARED
    cageencommit.cpp
)

set_target_properties(libcageencommit PROPERTIES
    PREFIX ""
    OUTPUT_NAME "libcageencommit"
)

target_link_libraries(libcageencommit PRIVATE
    Fcitx5::Core
    Fcitx5::Utils
    Threads::Threads
)
