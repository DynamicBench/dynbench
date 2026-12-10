# Official SOL-ExecBench PyTorch/CUDA/Triton grader image (aligned with NVIDIA/SOL-ExecBench, Apache-2.0).
# Built directly from DynBench's digest-pinned Python 3.12 base with GCC 13 + Ninja + SHA-256-pinned
# CUDA 12.8 nvcc (on x86_64) and PyTorch 2.8.0 / Triton 3.9.0 (native bfloat16, float8_e4m3fn, float4_e2m1fn_x2):
# - On linux/arm64 (e.g. macOS Docker): installs gcc-13/g++-13/ninja + native ARM64 CPU PyTorch 2.8.0.
# - On linux/amd64 (e.g. NVIDIA GPU hosts with --gpus all): installs official PyPI CUDA 12.8 PyTorch 2.8.0
#   + Triton 3.9.0 + CUDA 12.8 nvcc so both torch.utils.cpp_extension.load_inline and @triton.jit compile offline
#   inside --network none --read-only containers (fixing Triton 3.2-3.6 sm_89 FP8 double-rounding via fp16).
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

RUN set -e; \
    rm -f /etc/apt/apt.conf.d/docker-clean; \
    apt_opts="-o Acquire::Retries=10 -o Acquire::http::Pipeline-Depth=0"; \
    apt-get $apt_opts update -qq; \
    ok=0; \
    for attempt in 1 2 3 4 5; do \
        if DEBIAN_FRONTEND=noninteractive apt-get $apt_opts install -y --no-install-recommends \
            build-essential gcc-13 g++-13 ninja-build ca-certificates; then \
            ok=1; break; \
        fi; \
        sleep 3; \
    done; \
    [ "$ok" -eq 1 ]; \
    ln -sfn /usr/bin/gcc-13 /usr/local/bin/gcc; \
    ln -sfn /usr/bin/gcc-13 /usr/local/bin/cc; \
    ln -sfn /usr/bin/g++-13 /usr/local/bin/g++; \
    ln -sfn /usr/bin/g++-13 /usr/local/bin/c++; \
    command -v gcc g++ ninja; \
    apt-get clean && rm -rf /var/lib/apt/lists/*

RUN set -e; \
    if [ "$(uname -m)" = "x86_64" ]; then \
        python -c 'import hashlib, pathlib, subprocess, urllib.request; \
base = "https://developer.download.nvidia.com/compute/cuda/repos/debian12/x86_64/"; \
debs = [ \
    ("cuda-toolkit-config-common_13.5.37-1_all.deb", "ef94d6916ea5a0117aea24913a5d7077b968eaee79a038668dc638c6973c64f9"), \
    ("cuda-toolkit-12-config-common_12.9.79-1_all.deb", "ff767f224df30dc19faaf5b8b8f0393aadfa1ae9623aaeef7cdcbcc15b2f4271"), \
    ("cuda-toolkit-12-8-config-common_12.8.90-1_all.deb", "b89f78139b3a8afb9c63ec4dd13ee3ba109da9a51fa292ff1ff9d97d82f9868d"), \
    ("cuda-driver-dev-12-8_12.8.90-1_amd64.deb", "5ffbd709ee3ed8dee4d82a07de6c789efd4b37c3b23e72f59e0c519c1701a692"), \
    ("cuda-cudart-12-8_12.8.90-1_amd64.deb", "929554bc2f0831eefec4e212897d0cbb0db70cab75c5eeadd2a4a43e7d7ffb68"), \
    ("cuda-cudart-dev-12-8_12.8.90-1_amd64.deb", "b9e927a530535631f789098080e5e59bcc3bc2ac368d7c7af51ea4fbfe8ad7eb"), \
    ("cuda-cccl-12-8_12.8.90-1_amd64.deb", "873dbdfc3c1aa2806145c94ba75d058f658974ffa2366c4bba9190440bacece4"), \
    ("cuda-crt-12-8_12.8.93-1_amd64.deb", "92a3c8eda8d3a3a8f3de71e0acf4edb8be568b20792e5bf7618898a72ffd6d10"), \
    ("cuda-nvvm-12-8_12.8.93-1_amd64.deb", "9d27f5895dd5ea1bb8db3180faa30d5a3d2a50237ed5a82c2ec6b65665b6cba1"), \
    ("cuda-nvcc-12-8_12.8.93-1_amd64.deb", "eaa8aaa7fc4bfbf8f4bf10fd5a29f04e0cf60142e1a61de42f03aba76835070e"), \
]; \
tmp = pathlib.Path("/tmp/cuda_debs"); tmp.mkdir(parents=True, exist_ok=True); \
paths = []; \
[paths.append(str(tmp / name)) or (lambda data: (assert_ok := hashlib.sha256(data).hexdigest() == sha) or (_ for _ in ()).throw(AssertionError(f"sha256 mismatch for {name}")) if not (hashlib.sha256(data).hexdigest() == sha) else (tmp / name).write_bytes(data))(urllib.request.urlopen(base + name, timeout=180).read()) for name, sha in debs]; \
subprocess.run(["dpkg", "-i", *paths], check=True)'; \
        rm -rf /tmp/cuda_debs; \
        ln -sfn /usr/local/cuda-12.8 /usr/local/cuda; \
        /usr/local/cuda/bin/nvcc --version; \
    fi

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt
RUN set -e; \
    if [ "$(uname -m)" = "x86_64" ]; then \
        pip install --no-cache-dir --no-deps triton==3.9.0; \
    fi; \
    python -c 'import platform, torch; v = tuple(int(x) for x in torch.__version__.split("+")[0].split(".")[:2]); assert v >= (2, 8), f"expected torch>=2.8, got {torch.__version__}"; \
tv = tuple(int(x) for x in __import__("triton").__version__.split("+")[0].split(".")[:2]) if platform.machine() == "x86_64" else (3, 9); \
assert tv >= (3, 9), f"expected triton>=3.9, got {tv}"'

# Register UID 52003 (graderuser) in /etc/passwd so pwd.getpwuid(52003) succeeds in
# torch._inductor / triton / getpass after privilege drop, and expose PyTorch's bundled
# NVIDIA CUDA library headers (cusparse.h, cublas_v2.h, cublasLt.h, cusolverDn.h, ...)
# and shared libs inside /usr/local/cuda so load_inline (#include <ATen/cuda/CUDAContext.h>)
# compiles and links offline.
RUN set -e; \
    groupadd -g 52003 graderuser; \
    useradd -u 52003 -g 52003 -M -d /tmp -s /bin/sh graderuser; \
    python -c "import pwd; assert pwd.getpwuid(52003).pw_name == 'graderuser'"; \
    if [ "$(uname -m)" = "x86_64" ] && [ -d /usr/local/cuda/include ]; then \
        nv_root="$(python -c 'import pathlib, sysconfig; print(pathlib.Path(sysconfig.get_paths()["purelib"]) / "nvidia")')"; \
        mkdir -p /usr/local/cuda/lib64; \
        for inc_dir in "$nv_root"/*/include; do \
            [ -d "$inc_dir" ] || continue; \
            for item in "$inc_dir"/*; do \
                base="$(basename "$item")"; \
                case "$base" in __init__.py|__pycache__|'*') continue ;; esac; \
                [ -e "/usr/local/cuda/include/$base" ] || [ -L "/usr/local/cuda/include/$base" ] || ln -s "$item" "/usr/local/cuda/include/$base"; \
            done; \
        done; \
        for lib_dir in "$nv_root"/*/lib; do \
            [ -d "$lib_dir" ] || continue; \
            for item in "$lib_dir"/*.so*; do \
                [ -e "$item" ] || continue; \
                base="$(basename "$item")"; \
                [ -e "/usr/local/cuda/lib64/$base" ] || [ -L "/usr/local/cuda/lib64/$base" ] || ln -s "$item" "/usr/local/cuda/lib64/$base"; \
                case "$base" in *.so.*) \
                    unver="${base%%.so.*}.so"; \
                    [ -e "/usr/local/cuda/lib64/$unver" ] || [ -L "/usr/local/cuda/lib64/$unver" ] || ln -s "$item" "/usr/local/cuda/lib64/$unver"; \
                ;; esac; \
            done; \
        done; \
        for h in cusparse.h cublas_v2.h cublasLt.h cusolverDn.h cusolver_common.h; do \
            test -e "/usr/local/cuda/include/$h" || { echo "missing /usr/local/cuda/include/$h" >&2; exit 1; }; \
        done; \
    fi

ENV CUDA_HOME=/usr/local/cuda \
    PATH=/usr/local/cuda/bin:$PATH \
    LD_LIBRARY_PATH=/usr/local/cuda/lib64 \
    CC=/usr/local/bin/gcc \
    CXX=/usr/local/bin/g++ \
    CUDAHOSTCXX=/usr/local/bin/g++ \
    HOME=/tmp \
    TORCH_EXTENSIONS_DIR=/tmp/torch_extensions \
    TRITON_CACHE_DIR=/tmp/triton_cache \
    TRITON_DEFAULT_FP_FUSION=1 \
    GRADER_MEMORY=34359738368 \
    GRADER_FSIZE=8589934592 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    OMP_WAIT_POLICY=PASSIVE \
    PYTHONUNBUFFERED=1

COPY sol_execbench_grader.py /opt/sol_execbench_grader.py
RUN chmod 0644 /opt/sol_execbench_grader.py

ENTRYPOINT ["python", "/opt/sol_execbench_grader.py"]
