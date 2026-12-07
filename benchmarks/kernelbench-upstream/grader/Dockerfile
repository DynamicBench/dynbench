# Official KernelBench PyTorch/CUDA grader image (MIT, ScalingIntelligence/KernelBench).
# Built directly from DynBench's digest-pinned Python 3.12 base with version-pinned PyTorch,
# NumPy, and einops wheels plus host C/C++ (GCC 13) + Ninja + SHA-256-pinned CUDA 12.4 nvcc:
# - On linux/arm64 (e.g. macOS Docker): installs gcc-13/g++-13/ninja + native ARM64 CPU PyTorch.
# - On linux/amd64 (e.g. NVIDIA GPU hosts with --gpus all): installs official PyPI CUDA 12.4
#   PyTorch + Triton plus SHA-256-verified CUDA 12.4 nvcc/cudart-dev/cccl/crt/nvvm packages (~52 MB)
#   so both torch.utils.cpp_extension.load_inline (CUDA C++) and @triton.jit compile inside --read-only.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

# Native C/C++ compiler (GCC 13, supported natively by CUDA 12.4 nvcc) + Ninja for load_inline & Triton.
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

# On linux/amd64, install SHA-256-verified CUDA 12.4 nvcc + headers/stubs (~52 MB, matching torch==2.6.0+cu124)
# so CUDA C++ extensions via torch.utils.cpp_extension.load_inline compile cleanly offline.
RUN set -e; \
    if [ "$(uname -m)" = "x86_64" ]; then \
        python -c 'import hashlib, pathlib, subprocess, urllib.request; \
base = "https://developer.download.nvidia.com/compute/cuda/repos/debian12/x86_64/"; \
debs = [ \
    ("cuda-toolkit-config-common_13.5.37-1_all.deb", "ef94d6916ea5a0117aea24913a5d7077b968eaee79a038668dc638c6973c64f9"), \
    ("cuda-toolkit-12-config-common_12.9.79-1_all.deb", "ff767f224df30dc19faaf5b8b8f0393aadfa1ae9623aaeef7cdcbcc15b2f4271"), \
    ("cuda-toolkit-12-4-config-common_12.4.99-1_all.deb", "a7655cb53ebeddcf5d4cda9f152e63aa712566b2c5f0693ff6c75b690357d373"), \
    ("cuda-driver-dev-12-4_12.4.99-1_amd64.deb", "cf741cb80f64515c82de786e8dd0e05b5728fb31ee52ea4b302513e663bbb5eb"), \
    ("cuda-cudart-12-4_12.4.99-1_amd64.deb", "a20bb20bd31396a766057c36a9dbd7750e6b88d532bdbb5cd9d7b8f7bbce8162"), \
    ("cuda-cudart-dev-12-4_12.4.99-1_amd64.deb", "971eb8742ef5d5e7e80f1721ec6902c83b4680052c023f6828205f7448f82b30"), \
    ("cuda-cccl-12-4_12.4.99-1_amd64.deb", "f25fbe6029dfe9ecb5d6bd22b8d1b1e848e6f7d0b13b0c542ac1bf63d4024758"), \
    ("cuda-crt-12-4_12.4.99-1_amd64.deb", "b2cabf40b2d868720eec815f30e04d214b2de63cb888a71cf709305949d8847a"), \
    ("cuda-nvvm-12-4_12.4.99-1_amd64.deb", "8abe2a37f0e14169039b3540e7b1dbf8165c9bfb0917e03d10cf3212ead338e5"), \
    ("cuda-nvcc-12-4_12.4.99-1_amd64.deb", "e81aea421febb867607e8733c00368d80286ba548639df0219b1e634d1b74411"), \
]; \
tmp = pathlib.Path("/tmp/cuda_debs"); tmp.mkdir(parents=True, exist_ok=True); \
paths = []; \
[paths.append(str(tmp / name)) or (lambda data: (assert_ok := hashlib.sha256(data).hexdigest() == sha) or (_ for _ in ()).throw(AssertionError(f"sha256 mismatch for {name}")) if not (hashlib.sha256(data).hexdigest() == sha) else (tmp / name).write_bytes(data))(urllib.request.urlopen(base + name, timeout=180).read()) for name, sha in debs]; \
subprocess.run(["dpkg", "-i", *paths], check=True)'; \
        rm -rf /tmp/cuda_debs; \
        ln -sfn /usr/local/cuda-12.4 /usr/local/cuda; \
        /usr/local/cuda/bin/nvcc --version; \
    fi

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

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

# PyTorch + OpenMP/CUDA/Triton JIT map large virtual address space and write binary .npy IPC tensors.
# Point HOME / Torch extension / Triton JIT caches into /tmp so --read-only non-root uid 52003 succeeds.
ENV CUDA_HOME=/usr/local/cuda \
    PATH=/usr/local/cuda/bin:$PATH \
    LD_LIBRARY_PATH=/usr/local/cuda/lib64 \
    CC=/usr/local/bin/gcc \
    CXX=/usr/local/bin/g++ \
    CUDAHOSTCXX=/usr/local/bin/g++ \
    HOME=/tmp \
    TORCH_EXTENSIONS_DIR=/tmp/torch_extensions \
    TRITON_CACHE_DIR=/tmp/triton_cache \
    GRADER_MEMORY=34359738368 \
    GRADER_FSIZE=2147483648 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    OMP_WAIT_POLICY=PASSIVE

COPY script_grader.py /opt/script_grader.py
ENTRYPOINT ["python", "/opt/script_grader.py"]
