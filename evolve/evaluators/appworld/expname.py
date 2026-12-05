"""The AppWorld experiment name of one evaluation slice, and a lock that keeps it to one live run.

AppWorld saves a task's state to <APPWORLD_ROOT>/experiments/outputs/<experiment>/tasks/<task_id>/dbs after every
execution, and its grader reads the end state back from there. Until 2026-12-05 the experiment was the slice
directory's basename ("slice0"), shared by every run: in a sealed test the child and the control, 4 seeds each,
run the same task at the same moment, and 785 of 800 task runs of one test overlapped another run of the same task
under the same name, so a run could be graded on another run's state. The name now comes from the whole slice path.
"""
import fcntl
import hashlib
import os
import re


def experiment_name(out_dir: str) -> str:
    """Readable and unique per slice directory: '<run>.<seed>.<slice>.<hash of the absolute path>'."""
    path = os.path.abspath(out_dir)
    tail = [p for p in path.split(os.sep) if p][-3:]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", ".".join(tail))[-80:]
    return f"{slug}.{hashlib.sha1(path.encode()).hexdigest()[:8]}"


def lock_experiment(outputs_root: str, name: str):
    """Hold an exclusive lock on the experiment's output directory for the life of the run; raise if another live
    run holds it (two runs writing one dbs directory corrupt each other's grades). Keep the returned handle open."""
    d = os.path.join(outputs_root, name)
    os.makedirs(d, exist_ok=True)
    fh = open(os.path.join(d, ".run.lock"), "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise RuntimeError(f"AppWorld experiment {name!r} is in use by another live run")
    fh.write(str(os.getpid()))
    fh.flush()
    return fh
