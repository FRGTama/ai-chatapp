"""Tiny local HTTP service around the Laya typed-decision model.

Runs in the project's .venv (it needs laya + torch/onnxruntime), separate from the
stdlib-only chat server, so Laya can be started, stopped or swapped without touching
anything else.

    .venv\\Scripts\\python src\\laya_server.py            (port 8766)

Backends (swappable with environment variables):
    LAYA_BACKEND=onnx   (default when the file exists) ONNX Runtime with the 8-bit model from
                        src/laya_export_onnx.py, much less RAM than PyTorch
    LAYA_ONNX=path      which .onnx file (default models/laya-typed-decisions.int8.onnx)
    LAYA_BACKEND=torch  the original PyTorch model; LAYA_DEVICE=cpu|cuda

API
    GET  /health  -> {"ok": true, "model": ..., "device": ...}
    POST /decide  {"state": str|dict, "questions": {...}} -> Laya's result as JSON
"""

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("USE_TF", "0")  # avoids a known hang when TensorFlow is installed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = os.environ.get("LAYA_MODEL", "convaiinnovations/laya-typed-decisions")
DEVICE = os.environ.get("LAYA_DEVICE", "cpu")
PORT = int(os.environ.get("LAYA_PORT", "8766"))
ONNX_PATH = os.environ.get("LAYA_ONNX", os.path.join(ROOT, "models", MODEL.split("/")[-1] + ".int8.onnx"))
BACKEND = os.environ.get("LAYA_BACKEND", "onnx" if os.path.exists(ONNX_PATH) else "torch").lower()


def to_jsonable(x):
    """Laya results may hold numpy/torch values; make them plain JSON."""
    if isinstance(x, dict):
        return {str(k): to_jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple, set)):
        return [to_jsonable(v) for v in x]
    if hasattr(x, "tolist"):
        return to_jsonable(x.tolist())
    if hasattr(x, "item"):
        return x.item()
    if isinstance(x, (str, int, float, bool)) or x is None:
        return x
    if hasattr(x, "__dict__"):
        return to_jsonable(vars(x))
    return str(x)


def main():
    import laya  # imported here so --help etc. stay fast

    t = time.time()
    if BACKEND == "onnx":
        print(f"loading {MODEL} with ONNX Runtime from {ONNX_PATH} ...", flush=True)
        agent = laya.load(MODEL, backend="onnx", onnx_path=ONNX_PATH)
        where = f"onnx:{os.path.basename(ONNX_PATH)}"
    else:
        print(f"loading {MODEL} with PyTorch on {DEVICE} ...", flush=True)
        agent = laya.load(MODEL, device=DEVICE)
        where = f"torch:{DEVICE}"
    print(f"loaded in {time.time() - t:.1f}s", flush=True)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, obj, code=200):
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/health":
                return self.reply({"ok": True, "model": MODEL, "backend": where})
            self.reply({"error": "not found"}, 404)

        def do_POST(self):
            if self.path != "/decide":
                return self.reply({"error": "not found"}, 404)
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                t = time.time()
                result = agent.predict(body["state"], body["questions"])
                out = to_jsonable(result)
                if isinstance(out, dict):
                    out["_ms"] = round((time.time() - t) * 1000)
                self.reply(out)
            except Exception as e:
                self.reply({"error": f"{type(e).__name__}: {e}"}, 500)

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"laya decision service on http://127.0.0.1:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
