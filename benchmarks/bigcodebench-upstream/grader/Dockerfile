# Official BigCodeBench isolated deterministic unittest grader image.
# Built from DynBench's digest-pinned Python 3.12-slim base with version-pinned BigCodeBench
# evaluation libraries (aligned with bigcode-project/bigcodebench Docker/Evaluate.Dockerfile
# and Requirements/requirements-eval.txt), pre-downloaded NLTK corpora, and headless Matplotlib
# for 100% offline (--network none --read-only) grading.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ENV MPLBACKEND=Agg
ENV NLTK_DATA=/usr/share/nltk_data
ENV OPENBLAS_NUM_THREADS=1
ENV OMP_NUM_THREADS=1
ENV MKL_NUM_THREADS=1
ENV NUMEXPR_NUM_THREADS=1
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    zip \
    unzip \
    procps \
    libglib2.0-0t64 \
    libgomp1 \
    libsndfile1 \
    tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt \
    && python -m nltk.downloader -d /usr/share/nltk_data \
        stopwords punkt punkt_tab averaged_perceptron_tagger averaged_perceptron_tagger_eng \
        vader_lexicon words wordnet brown \
    && chmod -R a+rX /usr/share/nltk_data

COPY script_grader.py /opt/script_grader.py
ENTRYPOINT ["python", "/opt/script_grader.py"]
