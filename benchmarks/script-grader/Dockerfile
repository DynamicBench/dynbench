# Runs a pinned scorer script on an answer (script_grader.py), a candidate program against stdin/stdout tests
# (program_grader.py), or renders office files to text (office_render.py), with no network, read-only root, as
# unprivileged users. Same pinned base as python-code-grader. Benchmarks needing libraries or compilers build FROM
# this image in their own context.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f
COPY requirements-render.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-deps --only-binary=:all: --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY script_grader.py program_grader.py tool_server.py office_render.py /opt/
ENTRYPOINT ["python", "/opt/script_grader.py"]
