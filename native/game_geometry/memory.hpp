#pragma once
#include <stdexcept>
#ifdef _WIN32
#include <windows.h>
#include <psapi.h>
#else
#include <sys/resource.h>
#endif

inline double peakMiB() {
#ifdef _WIN32
  PROCESS_MEMORY_COUNTERS pm{};
  if (GetProcessMemoryInfo(GetCurrentProcess(), &pm, sizeof pm))
    return pm.PeakWorkingSetSize / 1048576.;
#else
  rusage usage{};
  if (getrusage(RUSAGE_SELF, &usage) == 0)
    return usage.ru_maxrss / 1024.;  // Linux reports KiB.
#endif
  throw std::runtime_error("peak memory unavailable");
}
