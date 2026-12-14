#!/bin/sh
# Print the machine description that every benchmark README quotes.
# Works on macOS (sysctl) and Linux (/proc, lscpu). Run from anywhere.
set -u
echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "os: $(uname -srm)"
if command -v sw_vers >/dev/null 2>&1; then
  echo "macos: $(sw_vers -productVersion) ($(sw_vers -buildVersion))"
fi
if command -v sysctl >/dev/null 2>&1 && sysctl -n machdep.cpu.brand_string >/dev/null 2>&1; then
  echo "cpu: $(sysctl -n machdep.cpu.brand_string)"
  echo "logical cpus: $(sysctl -n hw.logicalcpu)"
  # Core tiers, fastest first (hw.perflevelN). Two on most parts; three on
  # parts with a tier between performance and efficiency, where every tier
  # above the efficiency one is counted as performance and named.
  n=$(sysctl -n hw.nperflevels 2>/dev/null || echo 2)
  elvl=$((n - 1))
  i=0
  while [ "$i" -lt "$n" ]; do
    [ "$(sysctl -n hw.perflevel$i.name 2>/dev/null)" = Efficiency ] && elvl=$i
    i=$((i + 1))
  done
  p=0; detail=""; i=0
  while [ "$i" -lt "$n" ]; do
    if [ "$i" -ne "$elvl" ]; then
      c=$(sysctl -n hw.perflevel$i.physicalcpu 2>/dev/null || echo 0)
      p=$((p + c))
      detail="$detail${detail:+ + }$c $(sysctl -n hw.perflevel$i.name 2>/dev/null || echo level$i)"
    fi
    i=$((i + 1))
  done
  [ "$p" -gt 0 ] || p=?
  e=$(sysctl -n hw.perflevel$elvl.physicalcpu 2>/dev/null || echo ?)
  [ "$n" -gt 2 ] && p="$p ($detail)"
  echo "performance cores: $p  efficiency cores: $e  smt: none"
  tier_caches() {
    echo "$1 L1d: $(sysctl -n hw.perflevel$2.l1dcachesize) B  L2 (shared per cluster of $(sysctl -n hw.perflevel$2.cpusperl2)): $(sysctl -n hw.perflevel$2.l2cachesize) B"
  }
  # "P-core" is the fastest tier and "E-core" the efficiency tier; a tier
  # between them is "M-core", the letter the device tree gives it.
  tier_caches P-core 0
  i=1
  while [ "$i" -lt "$n" ]; do
    [ "$i" -ne "$elvl" ] && tier_caches M-core "$i"
    i=$((i + 1))
  done
  [ "$elvl" -ne 0 ] && tier_caches E-core "$elvl"
  echo "cache line: $(sysctl -n hw.cachelinesize) B  page: $(sysctl -n hw.pagesize) B  memory: $(( $(sysctl -n hw.memsize) / 1073741824 )) GiB"
  feats=$(sysctl -a 2>/dev/null | awk -F'[:. ]+' '/hw.optional.arm.FEAT_/ && $NF==1 {printf "%s ", $4}' | sed 's/FEAT_//g')
  echo "isa features: $feats"
  echo "power: $(pmset -g batt 2>/dev/null | head -1 | sed "s/Now drawing from //")"
elif [ -r /proc/cpuinfo ]; then
  echo "cpu: $(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2- | sed 's/^ //')"
  command -v lscpu >/dev/null 2>&1 && lscpu | grep -E 'Thread|Core|Socket|NUMA|L1d|L2|L3|MHz' | sed 's/  */ /g'
fi
echo "load average at start: $(uptime | sed "s/.*load average[s]*: //")"
echo "frequency: not published by the vendor for this part; see estimated clock below"
if command -v cc >/dev/null 2>&1; then
  echo "compiler: $(cc --version | head -1)"
fi
