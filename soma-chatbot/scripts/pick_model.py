"""Say which Gemma 4 size this machine can run: the 26B model or the smaller E4B.

    python scripts/pick_model.py          prints "base" or "fallback" and why
    python scripts/pick_model.py --quiet  prints only "base" or "fallback"

Used by setup.ps1 -Auto and deploy/prepare-model.sh --auto. Standard library only.

The rule is deliberately cautious. Gemma 4 26B needs about 18 GB for its 4-bit
weights, plus room for speech-to-text, the voice and the embedding model:
  - an NVIDIA GPU with 24 GB or more of memory: 26B ("base");
  - an Apple-silicon Mac with 48 GB or more of memory (the GPU shares it): 26B;
  - anything else, including every CPU-only laptop and 16 GB machines: E4B ("fallback").
"""
import ctypes
import os
import platform
import shutil
import subprocess
import sys

GPU_GB_FOR_BASE = 24
MAC_GB_FOR_BASE = 48


def total_memory_gb():
    try:
        if sys.platform == "win32":
            class Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                            ("avail", ctypes.c_ulonglong), ("page_total", ctypes.c_ulonglong), ("page_avail", ctypes.c_ulonglong),
                            ("virtual_total", ctypes.c_ulonglong), ("virtual_avail", ctypes.c_ulonglong),
                            ("extended", ctypes.c_ulonglong)]
            status = Status()
            status.length = ctypes.sizeof(Status)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            return status.total / 2**30
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout
            return int(out.strip()) / 2**30
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None


def nvidia_gpu_gb():
    """The largest NVIDIA GPU's memory in GB, or None when there is none (or nvidia-smi is missing)."""
    tool = shutil.which("nvidia-smi")
    if not tool:
        return None
    try:
        out = subprocess.run([tool, "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
        sizes = [int(line.strip()) for line in out.splitlines() if line.strip().isdigit()]
    except (OSError, subprocess.SubprocessError):
        return None
    return max(sizes) / 1024 if sizes else None


def choose(memory_gb, gpu_gb, apple_silicon):
    if gpu_gb is not None and gpu_gb >= GPU_GB_FOR_BASE:
        return "base", f"NVIDIA GPU with {gpu_gb:.0f} GB"
    if apple_silicon and memory_gb is not None and memory_gb >= MAC_GB_FOR_BASE:
        return "base", f"Apple-silicon Mac with {memory_gb:.0f} GB"
    if gpu_gb is not None:
        return "fallback", f"NVIDIA GPU with {gpu_gb:.0f} GB (26B needs {GPU_GB_FOR_BASE} GB)"
    memory = f"{memory_gb:.0f} GB of memory" if memory_gb is not None else "unknown memory"
    return "fallback", f"no large GPU found, {memory}: E4B runs on the processor, 26B would not fit or be far too slow"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    apple = sys.platform == "darwin" and platform.machine() == "arm64"
    pick, why = choose(total_memory_gb(), nvidia_gpu_gb(), apple)
    print(pick if "--quiet" in argv else f"{pick}: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
