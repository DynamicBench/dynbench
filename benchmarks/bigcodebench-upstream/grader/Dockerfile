# Official BigCodeBench isolated deterministic unittest grader image.
# Built from digest-pinned multi-arch Python 3.10-slim (matching official
# bigcode-project/bigcodebench Docker/Evaluate.Dockerfile) with version-pinned
# evaluation libraries aligned to Requirements/requirements-eval.txt (including
# tensorflow-cpu, keras, tkinter/tk, compatible numpy/scipy/matplotlib/seaborn/
# scikit-learn/wordcloud), pre-downloaded NLTK corpora, and headless Matplotlib
# for 100% offline (--network none --read-only) grading.
FROM python:3.10-slim@sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d

ENV MPLBACKEND=Agg
ENV NLTK_DATA=/usr/share/nltk_data
ENV OPENBLAS_NUM_THREADS=1
ENV OMP_NUM_THREADS=1
ENV MKL_NUM_THREADS=1
ENV NUMEXPR_NUM_THREADS=1
ENV TF_CPP_MIN_LOG_LEVEL=3
ENV TF_NUM_INTRAOP_THREADS=1
ENV TF_NUM_INTEROP_THREADS=1
ENV CUDA_VISIBLE_DEVICES=-1
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    zip \
    unzip \
    procps \
    python3-tk \
    tk \
    libtk8.6 \
    libtcl8.6 \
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
        vader_lexicon words wordnet omw-1.4 brown \
    && chmod -R a+rX /usr/share/nltk_data \
    && python -c "import sys, tkinter, turtle, numpy, scipy, pandas, matplotlib, seaborn, sklearn, wordcloud, tensorflow, keras, nltk; assert sys.version_info[:2] == (3, 10), sys.version"

COPY script_grader.py /opt/script_grader.py
ENTRYPOINT ["python", "/opt/script_grader.py"]
