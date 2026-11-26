@echo off
rem Windows build of remesh_guard (CGAL 6.0.1 headers + Boost 1.86 headers, no GMP: CGAL uses Boost.Multiprecision).
rem remesh_guard.exe: with the patched remesh_impl.h (cgal_override first on the include path);
rem remesh_plain.exe: stock CGAL, to check the port against the Python bindings.
call "C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat" >nul
set FLAGS=/nologo /O2 /EHsc /std:c++17 /bigobj /DNDEBUG /DCGAL_DISABLE_GMP=1 /DCGAL_NO_GMP=1 /DNOMINMAX
set INC=/I D:\tools\cgal_cpp\CGAL-6.0.1\include /I D:\tools\cgal_cpp\boost-1.86.0
cl %FLAGS% /I "%~dp0cgal_override" %INC% "%~dp0remesh_guard.cpp" /Fe:D:\tools\cgal_cpp\remesh_guard.exe /Fo:D:\tools\cgal_cpp\remesh_guard.obj
cl %FLAGS% %INC% "%~dp0remesh_guard.cpp" /Fe:D:\tools\cgal_cpp\remesh_plain.exe /Fo:D:\tools\cgal_cpp\remesh_plain.obj
