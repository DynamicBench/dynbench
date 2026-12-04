# Game Arena multi-game sandbox (google-deepmind/game_arena@6ddcc7dac06321472f2f22fabdeceab97eebeb73, Apache-2.0).
# Uses the same digest-pinned Python 3.12 base image as script-grader plus pinned python-chess
# for exact Game Arena chess_soft_parser_v1 and live deterministic chess play.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ENV PIP_ROOT_USER_ACTION=ignore
ENV PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir "chess==1.11.2"

COPY tool_server.py /opt/tool_server.py
ENTRYPOINT ["python", "/opt/tool_server.py"]
