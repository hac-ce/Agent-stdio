FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*
COPY langgraph-agent/requirements.txt ./requirements.txt
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN pip install --index-url "$PIP_INDEX_URL" -r requirements.txt
COPY langgraph-agent/app.py langgraph-agent/rag_pipeline.py langgraph-agent/rag_rerank.py ./
RUN useradd --system --create-home --uid 10001 app && mkdir /models /workspace && chown app:app /models /workspace
ENV HOME=/models HF_HOME=/models XDG_CACHE_HOME=/models/.cache
USER app
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "18100"]
