"""On-demand STEP 7 MCP runner: start, call, exit. No resident process.

Usage:
    python run_once.py <server_exe> <calls_json_file>

calls_json_file: [{"name": "step7_health_check", "arguments": {}}, ...]

The server is spawned only for this batch, stdin is closed afterwards,
and we wait for it to exit (killing the process tree only if it overruns).
Startup waiting is expected and allowed; long-term memory use is not.
Run this from the interactive desktop session for GenerateSource/Compile
work (SSH session 0 hangs); read-only calls also work over SSH.
"""
import json
import subprocess
import sys
import threading
import time

EXIT_WAIT_S = 30


def main() -> int:
    server, calls_file = sys.argv[1], sys.argv[2]
    calls = json.load(open(calls_file, encoding="utf-8"))
    t0 = time.time()
    proc = subprocess.Popen(
        [server], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )
    # Drain stderr continuously: the server logs tool tracebacks there, and
    # an undrained pipe fills up and deadlocks the server (2026-12-19).
    def _drain_stderr() -> None:
        for line in proc.stderr:
            print("[server]", line, end="", file=sys.stderr, flush=True)

    threading.Thread(target=_drain_stderr, daemon=True).start()

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def recv():
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("server closed stdout (see [server] stderr above)")
        return json.loads(line)

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "run-once", "version": "1"}}})
        recv()
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        results = []
        for i, call in enumerate(calls, start=2):
            send({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                  "params": {"name": call["name"],
                             "arguments": call.get("arguments", {})}})
            results.append({"name": call["name"], "response": recv()})
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    finally:
        # Use-and-exit: close stdin so the stdio server shuts itself down.
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=EXIT_WAIT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        print(f"[run-once] server exited rc={proc.returncode} "
              f"elapsed={time.time() - t0:.1f}s", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
