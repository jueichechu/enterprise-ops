"""Local, version-pinned sentence embeddings for exact cosine search."""
from hashlib import sha256
from pathlib import Path


REVISION = "751bff37182d3f1213fa05d7196b954e230abad9"
MODEL_ID = f"Xenova/all-MiniLM-L6-v2@{REVISION}:int8-mean-l2-v1"
FILES = {
    "model_quantized.onnx": "afdb6f1a0e45b715d0bb9b11772f032c399babd23bfc31fed1c170afc848bdb1",
    "tokenizer.json": "da0e79933b9ed51798a3ae27893d3c5fa4a201126cef75586296df9b4d2c62a0",
}


class SentenceEncoder:
    def __init__(self, directory: Path):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        for name, expected in FILES.items():
            if sha256((directory / name).read_bytes()).hexdigest() != expected:
                raise ValueError(f"Embedding file does not match the pinned revision: {name}")
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=256)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.model = ort.InferenceSession(str(directory / "model_quantized.onnx"), options,
                                          providers=["CPUExecutionProvider"])

    def encode(self, text: str) -> str:
        import numpy as np

        # One unpadded sequence per inference, so every output token participates in mean pooling.
        seq = self.tokenizer.encode(text)
        inputs = {"input_ids": [seq.ids], "attention_mask": [seq.attention_mask], "token_type_ids": [seq.type_ids]}
        tokens, = self.model.run(["last_hidden_state"], {k: np.asarray(v, dtype=np.int64) for k, v in inputs.items()})
        pooled = tokens[0].mean(axis=0)
        norm = np.linalg.norm(pooled)
        if pooled.shape != (384,) or not np.isfinite(norm) or norm == 0:
            raise ValueError("Invalid sentence embedding.")
        return "[" + ",".join(map(str, (pooled / norm).tolist())) + "]"
