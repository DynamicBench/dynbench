# Reusable NumPy-enabled script-grader image built directly from the digest-pinned Python base
# with hash-pinned wheels (zero dependence on pre-built local Docker tags).
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f
ENV OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
COPY requirements-render.txt requirements-numpy.txt /tmp/
RUN pip install --no-cache-dir --no-deps --only-binary=:all: --require-hashes \
        -r /tmp/requirements-render.txt -r /tmp/requirements-numpy.txt \
    && rm /tmp/requirements-render.txt /tmp/requirements-numpy.txt
COPY script_grader.py program_grader.py tool_server.py office_render.py /opt/
ENTRYPOINT ["python", "/opt/script_grader.py"]
