# Official IFBench deterministic verifier image (Apache-2.0, allenai/IFBench@488918665d53f867fa908a293769ec6e71e74aec).
# Built directly from DynBench's digest-pinned Python base with version-pinned dependencies,
# pre-downloaded NLTK corpora, and SHA-256-verified upstream verifier modules for 100% offline grading.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ENV NLTK_DATA=/usr/share/nltk_data
ENV PYTHONPATH=/opt

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-deps -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt \
    && python -m nltk.downloader -d /usr/share/nltk_data \
        punkt punkt_tab stopwords averaged_perceptron_tagger_eng \
    && chmod -R a+rX /usr/share/nltk_data

RUN mkdir -p /opt/ifbench/.nltk_data \
    && python -c 'import hashlib, pathlib, urllib.request; \
base = "https://raw.githubusercontent.com/allenai/IFBench/488918665d53f867fa908a293769ec6e71e74aec/ifbench"; \
expected = { \
    "__init__.py": "2a806107f115facaa3e7e6046ca97247237b4b113b514bcdd763b2530141f694", \
    "classic_instructions.py": "d26e642f2e71e4f57218e5e05f098a22e36311485779baac401161d3228c9973", \
    "instructions.py": "d3390118284ad4679f3c202ecfcd55811dc3e5a99fd94fced7320a7e718dcfdf", \
    "instructions_registry.py": "5119f2919261c77566f698f2f367883aff56cf89443bac5a56b6e30ddbd5aef9", \
    "instructions_util.py": "6996a6efaf6e3c92a2e926881eadc8c0262fb8d06c8cb56394ef7322f69e1930", \
}; \
dst = pathlib.Path("/opt/ifbench"); \
[dst.joinpath(n).write_bytes(d) for n, w in expected.items() for d in [urllib.request.urlopen(f"{base}/{n}", timeout=60).read()] if hashlib.sha256(d).hexdigest() == w or (_ for _ in ()).throw(SystemExit(f"sha256 mismatch for {n}"))]' \
    && chmod -R a+rX /opt/ifbench

COPY script_grader.py /opt/script_grader.py
ENTRYPOINT ["python", "/opt/script_grader.py"]
