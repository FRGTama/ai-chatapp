"""Export the Laya decision model to ONNX (and an 8-bit version) for laya_server.py.

ONNX Runtime with 8-bit weights needs far less RAM than PyTorch on the CPU. Run once:

    .venv\\Scripts\\python src\\laya_export_onnx.py

Writes models/laya-typed-decisions.onnx (full precision) and
models/laya-typed-decisions.int8.onnx (8-bit), in the graph shape laya's ONNXAgent expects:
inputs input_ids, attention_mask, marker_pos, marker_mask, qtype -> outputs logits, act_logits.
"""

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("USE_TF", "0")

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "models"
MODEL = os.environ.get("LAYA_MODEL", "convaiinnovations/laya-typed-decisions")
NAME = MODEL.split("/")[-1]


def main():
    import torch
    import laya

    OUT.mkdir(exist_ok=True)
    fp32 = OUT / f"{NAME}.onnx"
    int8 = OUT / f"{NAME}.int8.onnx"

    # nn.TransformerEncoderLayer's inference "fast path" is a fused op ONNX can't express.
    torch.backends.mha.set_fastpath_enabled(False)

    print(f"loading {MODEL} (PyTorch, CPU) ...", flush=True)
    agent = laya.load(MODEL, device="cpu")
    model = agent.model.eval()

    class Wrapped(torch.nn.Module):
        """Positional-only forward so the exporter sees exactly the five inputs."""
        def __init__(self, inner):
            super().__init__()
            self.inner = inner

        def forward(self, input_ids, attention_mask, marker_pos, marker_mask, qtype):
            return self.inner(input_ids, attention_mask, marker_pos, marker_mask, qtype)

    # Example batch: 2 rows, 64 tokens, 4 option markers (>= 2, see laya.onnx_agent's note on topk(2)).
    n, L, k = 2, 64, 4
    sample = (
        torch.randint(5, 1000, (n, L), dtype=torch.long),
        torch.ones((n, L), dtype=torch.long),
        torch.tensor([[10, 20, 30, 40]] * n, dtype=torch.long),
        torch.tensor([[True, True, True, False]] * n),
        torch.tensor([0, 2], dtype=torch.long),
    )
    names = ["input_ids", "attention_mask", "marker_pos", "marker_mask", "qtype"]
    dynamic = {"input_ids": {0: "batch", 1: "seq"}, "attention_mask": {0: "batch", 1: "seq"},
               "marker_pos": {0: "batch", 1: "options"}, "marker_mask": {0: "batch", 1: "options"},
               "qtype": {0: "batch"}, "logits": {0: "batch", 1: "options"}, "act_logits": {0: "batch"}}

    print(f"exporting -> {fp32}", flush=True)
    t = time.time()
    with torch.no_grad():
        torch.onnx.export(Wrapped(model), sample, str(fp32), input_names=names,
                          output_names=["logits", "act_logits"], dynamic_axes=dynamic,
                          opset_version=18, dynamo=False)
    print(f"  done in {time.time() - t:.0f}s, {fp32.stat().st_size / 1e6:.0f} MB", flush=True)

    print(f"quantizing to 8-bit -> {int8}", flush=True)
    from onnxruntime.quantization import QuantType, quantize_dynamic
    t = time.time()
    quantize_dynamic(str(fp32), str(int8), weight_type=QuantType.QInt8)
    print(f"  done in {time.time() - t:.0f}s, {int8.stat().st_size / 1e6:.0f} MB", flush=True)


if __name__ == "__main__":
    sys.exit(main())
