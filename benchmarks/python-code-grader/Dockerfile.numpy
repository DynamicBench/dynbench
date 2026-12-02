# The python-code-grader plus numpy, for official tests that import it (HumanEval+).
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f
# The test worker runs under a process limit; keep BLAS single-threaded.
ENV OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
COPY requirements-numpy.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-deps --only-binary=:all: --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY grader.py /opt/grader.py
ENTRYPOINT ["python", "/opt/grader.py"]
