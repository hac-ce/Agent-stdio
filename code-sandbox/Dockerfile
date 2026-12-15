FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY code-sandbox/requirements.txt ./requirements.txt
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN pip install --index-url "$PIP_INDEX_URL" -r requirements.txt
COPY code-sandbox/sandbox_server.py ./
# The server starts as root only so it can switch every run to a separate unprivileged uid; compose drops
# all other capabilities, mounts the root filesystem read-only and keeps the container off the internet.
RUN chmod 700 /app && chmod 600 /app/sandbox_server.py
EXPOSE 8000
CMD ["python", "-I", "/app/sandbox_server.py"]
