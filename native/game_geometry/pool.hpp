#pragma once
#include <algorithm>
#include <thread>
#ifdef __linux__
#include <fstream>
#include <string>
#include <sched.h>
#endif

namespace core {
#ifdef __linux__
// A fractional CPU budget cannot sustain another full barrier participant.
inline unsigned quotaLimit(unsigned cap, long long quota, long long period) {
  if (quota <= 0 || period <= 0)
    return cap;
  return unsigned(std::clamp(quota / period, 1LL, (long long)cap));
}

// Check visible parents too. A child may report "max" under a capped slice.
inline unsigned groupLimit(unsigned cap, const std::string &root, std::string path, bool unified) {
  if (path.find("..") != std::string::npos || path.empty() || path.front() != '/')
    path = "/";
  while (cap > 1) {
    std::string dir = root + path;
    long long quota, period;
    if (unified) {
      if (std::ifstream(dir + "/cpu.max") >> quota >> period)
        cap = quotaLimit(cap, quota, period);
    } else if ((std::ifstream(dir + "/cpu.cfs_quota_us") >> quota) &&
               (std::ifstream(dir + "/cpu.cfs_period_us") >> period)) {
      cap = quotaLimit(cap, quota, period);
    }
    if (path.empty() || path == "/")
      break;
    path.resize(path.rfind('/'));
  }
  return cap;
}
#endif

inline unsigned poolLimit(unsigned requested) {
  unsigned cap = std::min(requested, std::max(1u, std::thread::hardware_concurrency()));
#ifdef __linux__
  cpu_set_t allowed;
  if (sched_getaffinity(0, sizeof allowed, &allowed) == 0)
    cap = std::min(cap, unsigned(CPU_COUNT(&allowed)));
  std::ifstream groups("/proc/self/cgroup");
  std::string line, unified = "/", cpu;
  while (std::getline(groups, line)) {
    if (line.starts_with("0::")) {
      unified = line.substr(3);
      continue;
    }
    auto first = line.find(':'), last = line.find(':', first + 1);
    if (last != std::string::npos &&
        ("," + line.substr(first + 1, last - first - 1) + ",").find(",cpu,") != std::string::npos)
      cpu = line.substr(last + 1);
  }
  cap = groupLimit(cap, "/sys/fs/cgroup", unified, true);
  if (!cpu.empty()) {
    cap = groupLimit(cap, "/sys/fs/cgroup/cpu", cpu, false);
    cap = groupLimit(cap, "/sys/fs/cgroup/cpu,cpuacct", cpu, false);
  }
#endif
  return std::max(1u, cap);
}
} // namespace core
