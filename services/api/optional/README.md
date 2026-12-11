# Exact vector search

The local demo supports cosine search when PostgreSQL has the pgvector extension available. From the API Python environment in `services/api`, install the optional dependencies and download the pinned model files once. The encoder verifies both hashes and runs locally.

```sh
python -m pip install -r optional/requirements-vector.txt
revision=751bff37182d3f1213fa05d7196b954e230abad9
model_dir="$HOME/.cache/enterpriseops/models/$revision"
mkdir -p "$model_dir"
base="https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/$revision"
curl -fL "$base/tokenizer.json" -o "$model_dir/tokenizer.json"
curl -fL "$base/onnx/model_quantized.onnx" -o "$model_dir/model_quantized.onnx"
python -m enterpriseops_demo.evaluate_search --embedding-dir "$model_dir"
```

Start `python -m enterpriseops_demo --embedding-dir "$model_dir"` and choose **Meaning** in the investigation search. The index embeds the title and body of each assigned source as one sequence, up to 256 tokens. Each result carries its source reference and version. A missing or stale embedding makes vector search unavailable for that investigation until its index is rebuilt.

The [matched evaluation](../examples/retrieval/vector-baseline.json) includes both rankings' recall for every query. Each tenant has nine eligible synthetic sources and eight queries. Exact cosine ranking returns the five nearest sources even for a weak match.
