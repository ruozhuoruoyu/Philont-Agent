"""Run the proposer where it can see only its own workspace and the parent checkout.

The proposer is philont with a shell. Run as root in the host filesystem it could read the sealed pool, the
evaluator's per-task results, the AppWorld ground truth, and the earlier experiments on the same split (the
first eight proposers wandered into the evolver's home and read its runner scripts; none reached the sealed
directory, but nothing stopped them). So it runs:

  - in private mount and PID namespaces, with a fresh tmpfs over /root and over /tmp, and only the given
    directories mounted back at their own paths (rw or ro);
  - as an unprivileged uid (nobody by default), so it cannot unmount the tmpfs to uncover what is under it;
  - with an explicit environment (nothing inherited: no evaluator token, no sealed path).

Requires root (to set up the namespaces) and util-linux `unshare`, `mount`, `setpriv`. Network is shared with
the host because the proposer needs the model gateway.
"""
from __future__ import annotations

import os
import subprocess
import shlex
import shutil

NOBODY = (65534, 65534)
HIDE = ("/root", "/tmp", "/home", "/dev/shm")


def available() -> bool:
    return os.geteuid() == 0 and all(shutil.which(t) for t in ("unshare", "mount", "setpriv"))


def host_problem() -> str:
    """'' when the host can run sandboxed work. 2026-12-03: some root process replaced /dev/null with a regular
    file; every unprivileged redirect then failed ("could not open '/dev/null'") and runs went on, silently wrong."""
    import stat
    try:
        if not stat.S_ISCHR(os.stat("/dev/null").st_mode):
            return "/dev/null is not a character device (restore it: rm -f /dev/null; mknod -m 666 /dev/null c 1 3)"
    except OSError as e:
        return f"/dev/null: {e}"
    return ""


def chown_tree(path: str, uid: int = NOBODY[0], gid: int = NOBODY[1]) -> None:
    for root, dirs, files in os.walk(path):
        for n in dirs + files:
            try:
                os.lchown(os.path.join(root, n), uid, gid)
            except (FileNotFoundError, PermissionError):  # PermissionError: a supervisor-locked (immutable) file
                pass
    os.lchown(path, uid, gid)


def lock_files(paths: list[str]) -> list[str]:
    """Make files immutable (chattr +i): the sandboxed proposer can neither write, replace nor delete them, so an
    edit to a supervisor-blocked file fails at once instead of after a 90-minute turn (12-04: two steps in a row
    patched a blocked file it had been told about in archive.md). Returns the paths locked."""
    done = []
    for p in paths:
        if os.path.isfile(p) and subprocess.run(["chattr", "+i", p], capture_output=True).returncode == 0:
            done.append(p)
    return done


def unlock_tree(path: str) -> None:
    """Undo lock_files under `path` (before any rmtree: an immutable file cannot be deleted)."""
    if os.path.isdir(path):
        subprocess.run(["chattr", "-R", "-i", path], capture_output=True)


def wrap(cmd: list[str], env: dict[str, str], rw: list[str], ro: list[str], cwd: str,
         uid: int = NOBODY[0], gid: int = NOBODY[1], hide: tuple[str, ...] = HIDE) -> list[str]:
    """argv that runs `cmd` inside the sandbox. `rw`/`ro` are directories mounted back at their own path."""
    # A unique name from here, never the shell's $$: inside the new PID namespace $$ is always 1, so parallel
    # sandboxes shared one stage dir and each one's cleanup pulled the others' mounts away (12-03: tasks ended
    # in ~6 s with "special device /run/philont-evolve-sbx.1/N does not exist").
    import secrets
    stage = f"/run/philont-evolve-sbx.{os.getpid()}.{secrets.token_hex(6)}"
    lines = ["set -e", f"mkdir -p {stage}"]
    binds = [(p, False) for p in rw] + [(p, True) for p in ro]
    for i, (p, _) in enumerate(binds):
        lines.append(f"mkdir -p {stage}/{i} && mount --bind {shlex.quote(p)} {stage}/{i}")
    for h in hide:
        lines.append(f"[ -d {h} ] && mount -t tmpfs -o mode=755 tmpfs {h}")
    for i, (p, read_only) in enumerate(binds):
        q = shlex.quote(p)
        lines.append(f"mkdir -p {q} && mount --move {stage}/{i} {q}")
        if read_only:
            lines.append(f"mount -o remount,bind,ro {q}")
    # rmdir, never rm -r: if a move had failed, a stage dir would still be a bind of real data.
    lines.append(f"rmdir {stage}/* {stage}")
    lines.append("chmod 1777 /tmp")
    envs = " ".join(shlex.quote(f"{k}={v}") for k, v in env.items())
    run = " ".join(shlex.quote(c) for c in cmd)
    lines.append(f"cd {shlex.quote(cwd)}")
    lines.append(f"exec setpriv --reuid={uid} --regid={gid} --clear-groups --inh-caps=-all --no-new-privs "
                 f"env -i {envs} {run}")
    return ["unshare", "--mount", "--propagation", "private", "--pid", "--fork", "--mount-proc",
            "sh", "-c", "\n".join(lines)]
