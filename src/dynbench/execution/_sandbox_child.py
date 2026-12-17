"""Trusted Linux launcher. Invoked with -IS, never as preexec_fn in a threaded runner."""
import ctypes
import json
import os
import resource
import signal
import sys
import sysconfig
from pathlib import Path

LIBC = ctypes.CDLL(None, use_errno=True)
UID = 52005
RDONLY, NOSUID, NODEV, NOEXEC, REMOUNT = 1, 2, 4, 8, 32
BIND, REC, PRIVATE = 4096, 16384, 1 << 18


def checked(rc):
    if rc < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def mount(source, target, flags, fs=None, options=None):
    checked(LIBC.mount(os.fsencode(source), os.fsencode(target), fs, flags, options))


def bind(source, target, readonly=True):
    target.parent.mkdir(exist_ok=True, parents=True)
    if source.is_dir():
        if not target.is_dir():
            target.mkdir()
    else:
        target.touch()
    mount(source, target, BIND)
    mount(source, target, BIND | REMOUNT | NOSUID | NODEV | (RDONLY if readonly else NOEXEC))


def filesystem(config):
    os.umask(0o022)
    root = Path.cwd() / "root"
    root.mkdir()
    mount("none", "/", REC | PRIVATE)
    mount("tmpfs", root, NOSUID | NODEV, b"tmpfs", b"size=8m,mode=755")
    # A non-recursive bind excludes nested host mounts. Never expose /proc, /sys, the
    # repository, or user site packages. Mask the host's entire site-packages tree.
    stdlib = Path(sysconfig.get_path("stdlib"))
    lib = root / stdlib.relative_to("/")
    bind(stdlib, lib)
    if (lib / "site-packages").exists() and str(stdlib / "site-packages") not in config["mounts"]:
        mount("tmpfs", lib / "site-packages", RDONLY | NOSUID | NODEV, b"tmpfs", b"size=4k")
    multiarch = sysconfig.get_config_var("MULTIARCH")
    for library in ("libz.so.1", "libbz2.so.1.0", "liblzma.so.5", "libuuid.so.1", "libexpat.so.1",
                    "libffi.so.8", "libcrypto.so.3", "libssl.so.3", "libsqlite3.so.0", "libstdc++.so.6",
                    "libgcc_s.so.1", "libpthread.so.0", "libdl.so.2", "librt.so.1"):
        source = Path("/lib") / multiarch / library
        if source.exists():
            bind(source.resolve(), root / "lib" / multiarch / library)
    (root / "tmp").mkdir()
    mount("tmpfs", root / "tmp", NOSUID | NODEV | NOEXEC, b"tmpfs",
          f"size={config['tmpfs_mb']}m,mode=1777".encode())
    (root / "workspace").mkdir()
    (root / "workspace/attachments").symlink_to("/tmp/attachments")
    for target, source in config["mounts"].items():
        bind(Path(source), root / target.lstrip("/"))
    if config["harness"]:
        bind(Path.cwd() / "output", root / "output", readonly=False)
    mount("tmpfs", root, REMOUNT | RDONLY | NOSUID | NODEV)
    os.chroot(root)
    os.chdir("/tmp")
    sys.path[:] = [str(stdlib), str(stdlib / "lib-dynload"), "/usr/local/lib/python3.12/site-packages"]
    sys.dont_write_bytecode = True


def run(config):
    filesystem(config)
    checked(LIBC.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
    for name, limit in config["limits"].items():
        kind = getattr(resource, "RLIMIT_" + name)
        hard = resource.getrlimit(kind)[1]
        value = min(hard, limit) if hard != resource.RLIM_INFINITY else limit
        resource.setrlimit(kind, (value, value))
    # Match Docker's --cap-drop=ALL --cap-add=SETUID --cap-add=SETGID.
    # capset v3 takes a header followed by two 32-bit effective/permitted/inheritable triples.
    header = (ctypes.c_uint32 * 2)(0x20080522, 0)
    mask = (1 << 6) | (1 << 7)
    caps = (ctypes.c_uint32 * 6)(mask, mask, 0, 0, 0, 0)
    checked(LIBC.capset(header, caps))
    # Only the reviewed tool_server and pinned environment initialize with SETUID/GID.
    # The server itself drops both before constructing Environment or accepting calls.
    if config["harness"]:
        os.setgroups([])
        os.setgid(UID)
        os.setuid(UID)
        sys.argv = ["-c"]
        code = config["harness"]
    else:
        if Path("/opt/tau2_data").is_dir():
            os.environ["TAU2_DATA_DIR"] = "/opt/tau2_data"
        if Path("/opt/gaia2_filesystem").is_dir():
            os.environ["GAIA2_FS_BACKING_DIR"] = "/opt/gaia2_filesystem"
        sys.argv = ["/opt/tool_server.py"]
        code = Path(sys.argv[0]).read_bytes()
    exec(compile(code, sys.argv[0], "exec"), {"__name__": "__main__", "__file__": sys.argv[0]})


def main():
    checked(LIBC.prctl(1, signal.SIGKILL, 0, 0, 0))  # PR_SET_PDEATHSIG
    config = json.loads(Path("config.json").read_text())
    os.unshare(os.CLONE_NEWUSER)
    os.write(1, b"map\n")
    if os.read(0, 1) != b"+":
        raise SystemExit(1)
    os.unshare(os.CLONE_NEWNS | os.CLONE_NEWIPC | os.CLONE_NEWNET | os.CLONE_NEWPID)
    # Keep a tiny reaper outside the PID namespace. Killing PID 1 also kills
    # descendants that created their own sessions.
    ready, start = os.pipe()
    pid = os.fork()
    if pid:
        os.close(ready)
        os.setpgid(pid, pid)
        print(pid, flush=True)
        os.write(start, b"+")
        os.close(start)
        _, status = os.waitpid(pid, 0)
        if config["harness"] and os.path.isdir("output"):
            # Reclaim files/subdirs created by UID 52005 so non-root host cleanup always succeeds.
            for cur, dirs, files in os.walk("output", topdown=False):
                for entry in (*files, *dirs):
                    try:
                        os.lchown(os.path.join(cur, entry), 0, 0)
                    except OSError:
                        pass
        sys.exit(os.waitstatus_to_exitcode(status))
    os.close(start)
    checked(LIBC.prctl(1, signal.SIGKILL, 0, 0, 0))
    if os.read(ready, 1) != b"+":
        raise SystemExit(1)
    os.close(ready)
    run(config)


if __name__ == "__main__":
    main()
