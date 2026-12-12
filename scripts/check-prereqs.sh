#!/usr/bin/env bash
# Checks the tools and limits `make cluster` depends on. Exits 1 on a hard
# failure; prints WARN for things that usually cause trouble later.
set -uo pipefail

fail=0
ok()   { printf '  \033[32mOK\033[0m    %s\n' "$1"; }
warn() { printf '  \033[33mWARN\033[0m  %s\n' "$1"; }
bad()  { printf '  \033[31mFAIL\033[0m  %s\n' "$1"; fail=1; }

echo "Tools"
for tool in docker kind kubectl helm python3; do
  if command -v "$tool" >/dev/null 2>&1; then ok "$tool"; else bad "$tool not found (see docs/setup.md)"; fi
done

echo "Docker"
if docker info >/dev/null 2>&1; then
  ok "daemon running"
  mem_bytes=$(docker info --format '{{.MemTotal}}' 2>/dev/null || echo 0)
  mem_gb=$(( mem_bytes / 1024 / 1024 / 1024 ))
  if (( mem_gb >= 8 )); then ok "docker can use ${mem_gb} GB of memory"
  else warn "docker can use only ${mem_gb} GB; the full stack needs about 7 GB (raise memory= in .wslconfig)"; fi
else
  bad "docker daemon not reachable (is it running? are you in the docker group?)"
fi

echo "Kernel limits (kind 'too many open files' fix)"
if [[ "$(uname -s)" == "Linux" ]]; then
  watches=$(sysctl -n fs.inotify.max_user_watches 2>/dev/null || echo 0)
  instances=$(sysctl -n fs.inotify.max_user_instances 2>/dev/null || echo 0)
  if (( watches >= 524288 )); then ok "max_user_watches=$watches"
  else warn "max_user_watches=$watches (want 524288, see docs/setup.md step 4)"; fi
  if (( instances >= 512 )); then ok "max_user_instances=$instances"
  else warn "max_user_instances=$instances (want 512, see docs/setup.md step 4)"; fi
else
  ok "not Linux; Docker Desktop's VM manages these"
fi

echo "Python"
if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  ok "python $(python3 -c 'import platform; print(platform.python_version())')"
else
  bad "python 3.11+ required"
fi

exit $fail
