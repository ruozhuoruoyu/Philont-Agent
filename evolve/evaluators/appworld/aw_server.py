"""AppWorld environment service for one evaluation slice: one process, JSON lines over a Unix socket.

Ops: load / exec / task / state / evaluate / quit.
`evaluate` (the unit-test checker) and `load` / `quit` require the runner's token. The agent reaches this
service only through the `aw` CLI, which never sends a token, so the checker is not reachable from inside a
task — the agent under evaluation gets no oracle (the production condition). Ported from the philosophers
exp 116 adapter, with the oracle gate added.

Usage: AW_SERVER_TOKEN=<token> $APPWORLD_PY aw_server.py <socket_path>      (cwd must be APPWORLD_ROOT)
The token comes from the environment, never argv: argv is readable by any process through `ps`.
"""
import json
import os
import socket
import sys
import traceback

from appworld import AppWorld

sock_path = sys.argv[1]
token = os.environ.get("AW_SERVER_TOKEN") or (sys.argv[2] if len(sys.argv) > 2 else "")
if not token:
    sys.exit("AW_SERVER_TOKEN is not set")
if os.path.exists(sock_path):
    os.remove(sock_path)
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
# The agent runs as an unprivileged user in a sandbox where only this socket's private directory is mounted;
# privileged ops still need the token, which never enters the sandbox.
os.chmod(sock_path, 0o666)
srv.listen(8)
world = None
state = {"task_id": None, "execs": 0, "hist": [], "instruction": "", "supervisor": {}}
PRIVILEGED = {"load", "evaluate", "quit"}


def close_world():
    global world
    if world is not None:
        try:
            world.close()
        except Exception:
            pass
        world = None


def handle(req):
    global world
    op = req.get("op")
    if op in PRIVILEGED and req.get("token") != token:
        return {"ok": False, "error": f"op {op!r} is not available"}
    if op == "load":
        close_world()
        world = AppWorld(task_id=req["task_id"], experiment_name=req.get("experiment", "philont-evolve"), timeout_seconds=60)
        world.__enter__()
        sup = world.task.supervisor
        state.update({"task_id": req["task_id"], "execs": 0, "hist": [], "instruction": world.task.instruction,
                      "supervisor": {"first_name": sup.first_name, "last_name": sup.last_name, "email": sup.email, "phone_number": sup.phone_number}})
        return {"ok": True, "instruction": state["instruction"], "supervisor": state["supervisor"]}
    if world is None:
        return {"ok": False, "error": "no task loaded"}
    if op == "exec":
        code = str(req.get("code", ""))
        try:
            out = world.execute(code)
        except Exception as e:
            out = f"Execution raised: {str(e)[:800]}"
        out = out or ""
        state["execs"] += 1
        state["hist"].append({"code": code[:600], "out": out[:400]})
        return {"ok": True, "out": out[:6000], "completed": bool(world.task_completed()), "execs": state["execs"]}
    if op == "evaluate":
        try:
            d = world.evaluate().to_dict()
            return {"ok": True, "success": bool(d.get("success")), "difficulty": d.get("difficulty"), "num_tests": d.get("num_tests"),
                    "failures": [{"requirement": f.get("requirement", "")} for f in d.get("failures", [])],
                    "completed": bool(world.task_completed())}
        except Exception as e:
            return {"ok": False, "error": str(e)[:400]}
    if op == "task":
        return {"ok": True, "instruction": state["instruction"], "supervisor": state["supervisor"]}
    if op == "state":
        return {"ok": True, "task_id": state["task_id"], "execs": state["execs"]}
    if op == "quit":
        close_world()
        return {"ok": True, "bye": True}
    return {"ok": False, "error": f"unknown op {op}"}


while True:
    conn, _ = srv.accept()
    try:
        data = b""
        while not data.endswith(b"\n"):
            chunk = conn.recv(1 << 20)
            if not chunk:
                break
            data += chunk
        try:
            resp = handle(json.loads(data.decode() or "{}"))
        except Exception as e:
            resp = {"ok": False, "error": (str(e) + " " + traceback.format_exc()[-400:])[:800]}
        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode())
        if resp.get("bye"):
            conn.close()
            break
    except Exception as e:
        try:
            conn.sendall((json.dumps({"ok": False, "error": str(e)[:200]}) + "\n").encode())
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
