FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*
COPY langgraph-agent/requirements.txt ./requirements.txt
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN pip install --index-url "$PIP_INDEX_URL" -r requirements.txt
COPY langgraph-agent/app.py langgraph-agent/rag_pipeline.py langgraph-agent/rag_rerank.py langgraph-agent/mcp_tools.py langgraph-agent/turn_checkpoints.py langgraph-agent/rag_lexical.py langgraph-agent/mcp_registry.py langgraph-agent/token_budget.py ./
# Tokenizers for context budgeting are baked into the image (the /models volume would hide them).
# HF_ENDPOINT can point at a mirror; if the download fails the service falls back to the byte estimate.
ARG HF_ENDPOINT=https://huggingface.co
ENV TOKENIZER_CACHE_DIR=/opt/tokenizers TIKTOKEN_CACHE_DIR=/opt/tiktoken
RUN HF_ENDPOINT="$HF_ENDPOINT" python -c "from huggingface_hub import hf_hub_download; hf_hub_download('deepseek-ai/DeepSeek-V3', 'tokenizer.json', cache_dir='/opt/tokenizers')" \
    && python -c "import tiktoken; tiktoken.get_encoding('o200k_base')" \
    || echo 'tokenizer predownload failed; token budget will use the byte estimate'
RUN useradd --system --create-home --uid 10001 app && mkdir /models /workspace /checkpoints && chown app:app /models /workspace /checkpoints
ENV HOME=/models HF_HOME=/models XDG_CACHE_HOME=/models/.cache
USER app
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "18100"]
