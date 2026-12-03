# Official LiveCodeBench isolated deterministic Python execution grader image.
# Built directly from DynBench's digest-pinned Python 3.12-slim base for 100% offline
# (--network none --read-only), privilege-separated (UID 52004) grading of both
# standard-input (AtCoder/Codeforces) and call-based functional (LeetCode) tasks.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ENV PYTHONUNBUFFERED=1
ENV PYTHONWARNINGS=ignore

COPY run_bounded.py script_grader.py /opt/
RUN chmod 0644 /opt/run_bounded.py /opt/script_grader.py

ENTRYPOINT ["python", "/opt/script_grader.py"]
