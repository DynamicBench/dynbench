"""Privilege-separated Python code grader (python-code-grader/v2).

Threat model: the submission is hostile. It must not be able to (a) write or
forge the result, (b) read the private tests, (c) return objects that lie in
comparisons, or (d) tamper with the test runner.

Layout inside the container (started as root with only SETUID, SETGID and
DAC_READ_SEARCH; ``/input`` is readable by root only):

* parent (root): reads the private task, starts two workers, collects per-test
  verdicts, kills every worker process, cleans ``/output`` and writes the
  result last.
* submission worker (uid 52001, no capabilities): executes only the candidate
  code and answers function calls over a pipe. Values cross the pipe as tagged
  JSON, so only plain built-in values (never user classes) reach the tests.
* test worker (uid 52002, no capabilities): never executes candidate code. It
  runs the private tests against proxies that forward calls to the submission
  worker, and reports pass/fail per test to the parent.
"""
from __future__ import annotations

import json
import os
import resource
import select
import signal
import stat
import sys
import time

SUB_UID, TEST_UID = 52001, 52002
LOAD_TIMEOUT, CALL_TIMEOUT, TOTAL_TIMEOUT = 20.0, 40.0, 50.0
MAX_LINE = 16 * 1024 * 1024
VERSION = "python-code-grader/v2-privsep"

if hasattr(sys, "set_int_max_str_digits"):
    sys.set_int_max_str_digits(0)


# ------------------------------------------------------------ value codec

def encode(value, depth=0):
    """Encode a candidate return value as plain data.

    Subclasses of built-in types (Counter, OrderedDict, namedtuple, or a hostile
    ``str`` subclass with a lying ``__eq__``) are flattened to the base type via
    the base-class slots, so overridden methods are never consulted.
    """
    if depth > 64:
        raise TypeError("value nested too deeply")
    if value is None:
        return ["n"]
    if isinstance(value, bool):
        return ["b", value is True]
    if isinstance(value, int):
        return ["i", int.__repr__(int.__int__(value))]
    if isinstance(value, float):
        return ["f", float.__repr__(float.__float__(value))]
    if isinstance(value, complex):
        number = complex.__complex__(value)
        return ["c", float.__repr__(number.real), float.__repr__(number.imag)]
    if isinstance(value, str):
        return ["s", str.__str__(value)]
    if isinstance(value, (bytes, bytearray)):
        return ["y", bytes.hex(bytes(memoryview(value)))]
    if isinstance(value, dict):
        return ["d", [[encode(k, depth + 1), encode(v, depth + 1)] for k, v in dict.items(value)]]
    for base, tag in ((list, "l"), (tuple, "t"), (set, "S"), (frozenset, "F")):
        if isinstance(value, base):
            return [tag, [encode(item, depth + 1) for item in base.__iter__(value)]]
    raise TypeError(f"unsupported value type {type(value).__name__}")


def decode(node, depth=0):
    # Runs in the test worker on untrusted input: only built-in types come out.
    if depth > 64 or not isinstance(node, list) or not node or not isinstance(node[0], str):
        raise ValueError("malformed value")
    tag = node[0]
    if tag == "n":
        return None
    if tag == "b" and type(node[1]) is bool:
        return bool(node[1])
    if tag == "i":
        return int(str(node[1]))
    if tag == "f":
        return float(str(node[1]))
    if tag == "c":
        return complex(float(str(node[1])), float(str(node[2])))
    if tag == "s" and type(node[1]) is str:
        return str(node[1])
    if tag == "y":
        return bytes.fromhex(str(node[1]))
    if tag in ("l", "t", "S", "F") and type(node[1]) is list:
        items = [decode(item, depth + 1) for item in node[1]]
        return {"l": list, "t": tuple, "S": set, "F": frozenset}[tag](items)
    if tag == "d" and type(node[1]) is list:
        return {decode(k, depth + 1): decode(v, depth + 1) for k, v in node[1]}
    raise ValueError("malformed value")


# ------------------------------------------------------------ pipe helpers

class Channel:
    def __init__(self, read_fd=None, write_fd=None):
        self.read_fd, self.write_fd, self.buffer = read_fd, write_fd, b""

    def send(self, message):
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        while data:
            data = data[os.write(self.write_fd, data):]

    def recv(self, timeout):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("peer timed out")
            ready, _, _ = select.select([self.read_fd], [], [], remaining)
            if not ready:
                raise TimeoutError("peer timed out")
            chunk = os.read(self.read_fd, 1 << 16)
            if not chunk:
                raise EOFError("peer closed")
            self.buffer += chunk
            if len(self.buffer) > MAX_LINE:
                raise ValueError("peer message too large")
        line, self.buffer = self.buffer.split(b"\n", 1)
        return json.loads(line)


def drop_privileges(uid, nproc, address_space):
    resource.setrlimit(resource.RLIMIT_NPROC, (nproc, nproc))
    if address_space:
        resource.setrlimit(resource.RLIMIT_AS, (address_space, address_space))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)  # from root to non-root: all capabilities are cleared
    os.chdir("/tmp")
    os.umask(0o077)


def close_except(keep):
    for fd in range(3, 1024):
        if fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass


def quiet_stdio():
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)


# ------------------------------------------------------------ workers

def submission_worker(source, channel):
    drop_privileges(SUB_UID, nproc=16, address_space=768 * 1024 * 1024)
    namespace = {"__name__": "__submission__"}
    try:
        exec(compile(source, "<submission>", "exec"), namespace, namespace)
        names = sorted(k for k, v in namespace.items() if callable(v) and not k.startswith("__"))
        channel.send({"load": "ok", "callables": names})
    except BaseException:
        channel.send({"load": "error"})
        return
    while True:
        try:
            request = channel.recv(3600)
        except BaseException:
            return
        try:
            args = [decode(a) for a in request["args"]]
            kwargs = {str(k): decode(v) for k, v in request["kwargs"].items()}
            value = namespace[request["name"]](*args, **kwargs)
            reply = {"ok": encode(value)}
        except BaseException as error:  # includes SystemExit from candidate code
            reply = {"error": type(error).__name__[:64]}
        try:
            channel.send(reply)
        except BaseException:
            return


class CandidateError(Exception):
    pass


def test_worker(task, channel, report):
    drop_privileges(TEST_UID, nproc=8, address_space=0)
    payload = task["payload"]
    reference = payload.get("reference", {})
    official = reference.get("test")
    tests = reference.get("tests", [])
    entry_point = reference.get("entry_point") or payload.get("entry_point")
    try:
        loaded = channel.recv(LOAD_TIMEOUT)
    except BaseException as error:
        report.send({"load": "timeout" if isinstance(error, TimeoutError) else "crashed"})
        return
    if loaded.get("load") != "ok":
        report.send({"load": "error"})
        return
    callables = [n for n in loaded.get("callables", []) if isinstance(n, str)]
    report.send({"load": "ok"})
    state = {"alive": True}

    def proxy(name):
        def call(*args, **kwargs):
            if not state["alive"]:
                raise CandidateError("submission worker unavailable")
            channel.send({"name": name, "args": [encode(a) for a in args],
                          "kwargs": {k: encode(v) for k, v in kwargs.items()}})
            try:
                reply = channel.recv(CALL_TIMEOUT)
            except BaseException:
                state["alive"] = False
                raise CandidateError("submission call failed") from None
            if "ok" not in reply:
                raise CandidateError("candidate raised")
            try:
                return decode(reply["ok"])
            except Exception:
                state["alive"] = False
                raise CandidateError("malformed candidate value") from None
        call.__name__ = name
        return call

    namespace = {"__name__": "__tests__"}
    if isinstance(official, str):
        prompt = payload.get("prompt")
        if isinstance(prompt, str):
            try:  # trusted dataset prompt: defines helpers such as poly()/encode_cyclic()
                exec(compile(prompt, "<prompt>", "exec"), namespace, namespace)
            except Exception:
                pass
    for name in callables:
        namespace[name] = proxy(name)
    if isinstance(official, str):
        verdict = "passed"
        try:
            exec(compile(official, "<official-test>", "exec"), namespace, namespace)
            check = namespace.get("check")
            if not callable(check) or not isinstance(entry_point, str) or entry_point not in callables:
                verdict = "invalid_official_test_protocol" if not callable(check) else "entry_point_missing"
            else:
                check(namespace[entry_point])
        except Exception:
            verdict = "official_test_failed"
        report.send({"test": 0, "verdict": verdict})
    else:
        for index, test in enumerate(tests):
            verdict = "passed"
            if not isinstance(test, str):
                verdict = f"invalid_test_{index}"
            else:
                try:
                    exec(compile(test, f"<test-{index}>", "exec"), namespace, namespace)
                except Exception:
                    verdict = f"test_{index}_failed"
            report.send({"test": index, "verdict": verdict})
    report.send({"done": True})


# ------------------------------------------------------------ parent

def spawn(target):
    pid = os.fork()
    if pid == 0:
        code = 0
        try:
            target()
        except BaseException:
            code = 1
        os._exit(code)
    return pid


def kill_uid(uid):
    # kill(-1) from a process running as ``uid`` signals every process with that
    # uid in this PID namespace, including daemonised grandchildren.
    for _ in range(3):
        pid = os.fork()
        if pid == 0:
            try:
                os.setgid(uid)
                os.setuid(uid)
                os.kill(-1, signal.SIGKILL)
            finally:
                os._exit(0)
        os.waitpid(pid, 0)


def remove_tree_as(uid, path):
    pid = os.fork()
    if pid == 0:
        try:
            os.setgid(uid)
            os.setuid(uid)
            remove_owned(path, uid)
        finally:
            os._exit(0)
    os.waitpid(pid, 0)


def remove_owned(path, uid):
    for name in os.listdir(path):
        full = os.path.join(path, name)
        try:
            info = os.lstat(full)
            if info.st_uid != uid:
                continue
            if stat.S_ISDIR(info.st_mode):
                os.chmod(full, 0o700)
                remove_owned(full, uid)
                os.rmdir(full)
            else:
                os.unlink(full)
        except OSError:
            pass


def write_new(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def main():
    with open("/input/task.json", encoding="utf-8") as handle:
        task = json.load(handle)
    payload = task["payload"]
    task_id = task.get("task_id")
    reference = payload.get("reference", {})
    code = payload.get("submission", {}).get("code")
    official = reference.get("test")
    tests = reference.get("tests", [])
    failures, tests_run = [], 0
    if not isinstance(code, str) or (not isinstance(tests, list) and not isinstance(official, str)):
        failures.append("invalid_submission_protocol")
    else:
        prompt = payload.get("prompt", "")
        source = (prompt + "\n" + code) if isinstance(official, str) and isinstance(prompt, str) else code
        expected = 1 if isinstance(official, str) else len(tests)
        sub_req_r, sub_req_w = os.pipe()
        sub_resp_r, sub_resp_w = os.pipe()
        report_r, report_w = os.pipe()

        def run_submission():
            close_except({sub_req_r, sub_resp_w})
            quiet_stdio()
            submission_worker(source, Channel(sub_req_r, sub_resp_w))

        def run_tests():
            close_except({sub_req_w, sub_resp_r, report_w})
            quiet_stdio()
            test_worker(task, Channel(sub_resp_r, sub_req_w), Channel(write_fd=report_w))

        sub_pid = spawn(run_submission)
        test_pid = spawn(run_tests)
        for fd in (sub_req_r, sub_req_w, sub_resp_r, sub_resp_w, report_w):
            os.close(fd)
        report, verdicts, deadline, status = Channel(report_r), {}, time.monotonic() + TOTAL_TIMEOUT, None
        try:
            while True:
                message = report.recv(max(0.0, deadline - time.monotonic()))
                if "load" in message:
                    status = message["load"]
                    if status != "ok":
                        break
                elif "test" in message and isinstance(message.get("verdict"), str):
                    verdicts[int(message["test"])] = message["verdict"][:64]
                elif message.get("done"):
                    break
        except BaseException:
            status = status or "timeout"
            failures.append("grader_worker_timeout_or_crash")
        for pid in (sub_pid, test_pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        kill_uid(SUB_UID)
        kill_uid(TEST_UID)
        for pid in (sub_pid, test_pid):
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass
        if status != "ok":
            failures.append("submission_error" if status == "error" else f"submission_load_{status}")
        tests_run = expected
        for index in range(expected):
            verdict = verdicts.get(index)
            if verdict is None:
                failures.append(f"test_{index}_not_run")
            elif verdict != "passed":
                failures.append(verdict)
    # Anything the workers left in /output is discarded before the verdict is written.
    remove_tree_as(SUB_UID, "/output")
    remove_tree_as(TEST_UID, "/output")
    for name in ("result.json", "trace.jsonl"):
        try:
            os.unlink(os.path.join("/output", name))
        except FileNotFoundError:
            pass
    failures = list(dict.fromkeys(failures))
    result = {"task_id": task_id, "passed": not failures, "failed_tests": failures,
              "tests_run": tests_run, "grader_version": VERSION}
    write_new("/output/result.json", json.dumps(result, sort_keys=True))
    write_new("/output/trace.jsonl", json.dumps({"event": "grader_complete", "tests_run": tests_run,
                                                 "grader_version": VERSION}) + "\n")


if __name__ == "__main__":
    main()
