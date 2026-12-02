# Official KernelBench PyTorch/CUDA grader image (MIT, ScalingIntelligence/KernelBench).
# Built directly from DynBench's digest-pinned Python 3.12 base with version-pinned PyTorch,
# NumPy, and einops wheels:
# - On linux/arm64 (e.g. macOS Docker): installs native ARM64 CPU PyTorch for numerical functional checks.
# - On linux/amd64 (e.g. NVIDIA GPU hosts with --gpus all): installs official PyPI CUDA 12.x PyTorch + Triton.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

# PyTorch + OpenMP/CUDA/Triton JIT map large virtual address space and write binary .npy IPC tensors.
# Use passive single-thread OpenMP on CPU to avoid CFS spinlock contention inside CPU-capped containers.
ENV GRADER_MEMORY=34359738368
ENV GRADER_FSIZE=2147483648
ENV OMP_NUM_THREADS=1
ENV OPENBLAS_NUM_THREADS=1
ENV MKL_NUM_THREADS=1
ENV OMP_WAIT_POLICY=PASSIVE

COPY script_grader.py /opt/script_grader.py
ENTRYPOINT ["python", "/opt/script_grader.py"]
