# Official AetherCode competitive programming grader image (C++17 + MikeMirzayanov/testlib.h).
# Built directly from DynBench's digest-pinned Python base with g++ and SHA-256-pinned testlib.h (MIT)
# for 100% offline, deterministic, privilege-separated execution of candidate solutions and special judges.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

RUN apt-get update \
    && apt-get install -y --no-install-recommends g++ \
    && rm -rf /var/lib/apt/lists/*

# Pin MikeMirzayanov/testlib@4f3df1d02ff0d5c8c29195b3c7dbec6db45118df (MIT) by SHA-256.
# Provide both <testlib.h> and <testlib/testlib.h> include paths (2 upstream checkers use "testlib/testlib.h"),
# add a 1-line readLong(int, int) overload for upstream checker id=60157 (disambiguates long long vs unsigned long long),
# and precompile both testlib.h and <bits/stdc++.h> into GCC .gch PCH directories for sub-second compilation.
RUN mkdir -p /opt/testlib/testlib \
    && python -c 'import hashlib, pathlib, urllib.request; \
url = "https://raw.githubusercontent.com/MikeMirzayanov/testlib/4f3df1d02ff0d5c8c29195b3c7dbec6db45118df/testlib.h"; \
expected = "70683174e7e4d99a5ee46d47aa4fa2d12fc85631443181a12a2e5023152397f0"; \
data = urllib.request.urlopen(url, timeout=60).read(); \
assert hashlib.sha256(data).hexdigest() == expected, f"sha256 mismatch: {hashlib.sha256(data).hexdigest()}"; \
text = data.decode("utf-8"); \
needle = "long long readLong(long long minv, long long maxv, const std::string &variableName = \"\");"; \
assert needle in text, "expected readLong declaration not found"; \
compat = needle + "\n    long long readLong(int minv, int maxv, const std::string &variableName = \"\") { return readLong((long long)minv, (long long)maxv, variableName); }"; \
pathlib.Path("/opt/testlib/testlib.h").write_text(text.replace(needle, compat, 1), encoding="utf-8")' \
    && ln -s /opt/testlib/testlib.h /opt/testlib/testlib/testlib.h \
    && mkdir -p /opt/testlib/testlib.h.gch \
    && g++ -O1 -std=c++17 -x c++-header /opt/testlib/testlib.h -o /opt/testlib/testlib.h.gch/O1.gch \
    && g++ -O2 -std=c++17 -x c++-header /opt/testlib/testlib.h -o /opt/testlib/testlib.h.gch/O2.gch \
    && STDCXX_H="$(printf '#include <bits/stdc++.h>\n' | g++ -E -x c++ - | grep -m1 -o '/usr/include/[^"]*bits/stdc++.h')" \
    && mkdir -p "${STDCXX_H}.gch" \
    && g++ -O1 -std=c++17 -x c++-header "${STDCXX_H}" -o "${STDCXX_H}.gch/O1.gch" \
    && g++ -O2 -std=c++17 -x c++-header "${STDCXX_H}" -o "${STDCXX_H}.gch/O2.gch" \
    && chmod -R a+rX /opt/testlib "${STDCXX_H}.gch"

COPY run_bounded.py aethercode_grader.py /opt/
ENTRYPOINT ["python", "/opt/aethercode_grader.py"]
