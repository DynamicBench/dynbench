FROM python:3.12-slim@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f
RUN useradd -u 10001 -m agent
COPY agent.py /app/agent.py
USER 10001
ENTRYPOINT ["python", "/app/agent.py"]
