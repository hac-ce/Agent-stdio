"""Full local smoke: Spring login/Bot -> LangGraph -> Spring gateway -> mock providers."""

import json
import os
import contextlib
import logging
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx

from test_langgraph_integration import ROOT, Upstream, is_compaction, wait_port


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start(command, env, cwd, log_path):
    with open(log_path, "w", encoding="utf-8") as output:
        return subprocess.Popen(command, env=env, cwd=cwd,
                                stdout=output, stderr=subprocess.STDOUT)


def check_compaction(client, headers):
    bot = client.post("/api/bot-data/bots", headers=headers, json={
        "name": "Compaction test", "defaultModel": "smoke-model", "modelSource": "account_pool", "mode": "chat"})
    assert bot.status_code == 201, bot.text
    path = f"/api/bot-data/bots/{bot.json()['id']}/conversations"
    conversation = client.post(path, headers=headers, json={"title": "Compaction test"})
    assert conversation.status_code == 201, conversation.text
    base = f"{path}/{conversation.json()['id']}"

    def chat(question):
        start = len(Upstream.calls)
        receipt = client.post(base + "/chat", headers=headers,
                              json={"text": question, "requestId": secrets.token_hex(16)})
        assert receipt.status_code == 201, receipt.text
        for _ in range(200):
            turn = client.get(base + "/turns/" + receipt.json()["id"]).json()
            if turn["status"] in ("done", "error"):
                break
            time.sleep(0.1)
        assert turn["status"] == "done", turn
        calls = [request for _, request in Upstream.calls[start:] if request["model"] == "success-native"]
        assert calls[-1]["messages"][-1]["content"] == question
        compactions = [request for request in calls if is_compaction(request)]
        assert all(not request.get("stream") and not request.get("tools") for request in compactions)
        inputs = [json.loads(request["messages"][-1]["content"]) for request in compactions]
        return inputs, calls[-1]["messages"]

    padding = " abcdefghij" * 1550
    first = "Use the Atlas model." + padding
    second = "Verify the Boreal route." + padding
    assert not chat(first)[0]
    assert client.get(base + "/summary").status_code == 204

    inputs, messages = chat(second)
    assert len(inputs) == 1 and inputs[0]["previous_summary"] == ""
    assert inputs[0]["older_messages"][0]["content"].startswith("Use the Atlas model.")
    assert all("Boreal" not in item["content"] for item in inputs[0]["older_messages"])
    summary = client.get(base + "/summary").json()
    assert summary["coveredMessageId"] > 0 and "Atlas" in summary["content"]
    assert any(summary["content"] in message["content"] for message in messages)

    inputs, messages = chat("Short follow-up after compaction.")
    assert not inputs and all(message["content"] != first for message in messages)
    assert any(summary["content"] in message["content"] for message in messages)

    inputs, messages = chat("compact-failure marker." + padding)
    assert len(inputs) == 1 and inputs[0]["previous_summary"] == summary["content"]
    assert any(item["content"].startswith("Verify the Boreal route.") for item in inputs[0]["older_messages"])
    assert all("Use the Atlas model." not in item["content"] for item in inputs[0]["older_messages"])
    newer = client.get(base + "/summary").json()
    assert newer["coveredMessageId"] > summary["coveredMessageId"] and "Boreal" in newer["content"]
    assert any(newer["content"] in message["content"] for message in messages)

    inputs, messages = chat("Continue the work." + padding)
    assert len(inputs) == 1
    assert any("compact-failure marker" in message["content"] for message in messages)
    assert any(newer["content"] in message["content"] for message in messages)
    assert client.get(base + "/summary").json() == newer
    assert any(message["content"] == first for message in client.get(base + "/messages").json())
    print("PASS: context compaction, incremental checkpoint, recent history, and fallback")


def check_tool_approval(client, headers, root, user_id, restart_agent):
    bot = client.post("/api/bot-data/bots", headers=headers, json={
        "name": "Approval test", "defaultModel": "smoke-model", "modelSource": "account_pool",
        "mode": "agent", "tools": ["workspace_file"]})
    assert bot.status_code == 201, bot.text
    bot_id = bot.json()["id"]
    path = f"/api/bot-data/bots/{bot_id}/conversations"
    file = root / user_id / bot_id / "approval.txt"

    def until(base, expected):
        for _ in range(150):
            state = client.get(base).json()
            if state["status"] == expected or state["status"] == "error":
                break
            time.sleep(0.1)
        assert state["status"] == expected, state

    for approved, crash in ((False, False), (True, False), (True, True)):
        file.unlink(missing_ok=True)
        conversation = client.post(path, headers=headers, json={"title": "Approval test"})
        assert conversation.status_code == 201, conversation.text
        base = f"{path}/{conversation.json()['id']}"
        receipt = client.post(base + "/chat", headers=headers, json={
            "text": "Write workspace file approval.txt please." + (" interrupt test" if crash else ""),
            "requestId": secrets.token_hex(16)})
        assert receipt.status_code == 201, receipt.text
        turn = base + "/turns/" + receipt.json()["id"]
        until(turn, "awaiting_approval")
        assert not file.exists()
        pending = client.get(turn + "/approval").json()
        assert pending["actions"] == [{"action": "write", "path": "approval.txt"}], pending
        if approved and not crash:
            start = len(Upstream.calls)
            restart_agent()
        wrong = client.post(turn + "/continue", headers=headers, json={"approvalId": "wrong", "approved": True})
        assert wrong.status_code == 409, wrong.text
        decision = {"approvalId": pending["id"], "approved": approved}
        for _ in range(2):
            response = client.post(turn + "/continue", headers=headers, json=decision)
            assert response.status_code == 200, response.text
        if crash:
            assert Upstream.recovery_waiting.wait(10), "The Agent did not reach the post-write model call"
            assert file.read_text(encoding="utf-8") == "approved content"
            try:
                restart_agent()
                until(turn, "interrupted")
            finally:
                Upstream.recovery_release.set()
            # A manual edit distinguishes resuming from replaying the completed write.
            file.write_text("edited after interruption", encoding="utf-8")
            response = client.post(turn + "/continue", headers=headers, json={})
            assert response.status_code == 200, response.text
        until(turn, "done")
        assert file.exists() == approved
        if approved:
            assert file.read_text(encoding="utf-8") == ("edited after interruption" if crash else "approved content")
        if approved and not crash:
            successful_calls = [request for _, request in Upstream.calls[start:] if request["model"] == "success-native"]
            assert len(successful_calls) == 1
            assert any(message["role"] == "tool" for message in successful_calls[0]["messages"])
        calls = client.get(turn + "/tools").json()
        assert len(calls) == 1 and calls[0]["ok"] == approved, calls
    print("PASS: workspace approval, Python restart, and interrupted model call without replaying file writes")


def main():
    local_embedding = os.environ.get("RAG_TEST_LOCAL_EMBEDDING") == "1"
    rerank_mode = os.environ.get("RAG_RERANK_MODE", "bm25")
    assert rerank_mode in ("bm25", "cross_encoder")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    docker = shutil.which("docker")
    if not docker or subprocess.run([docker, "info"], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL).returncode != 0:
        print("SKIP: full-chain test requires a running Docker daemon for pgvector")
        return
    pg_password = secrets.token_urlsafe(24)
    container = subprocess.check_output([
        docker, "run", "--rm", "-d", "-e", f"POSTGRES_PASSWORD={pg_password}",
        "-e", "POSTGRES_USER=bot_rag", "-e", "POSTGRES_DB=bot_rag",
        "-p", "127.0.0.1::5432", "pgvector/pgvector:pg16"], text=True).strip()
    pg_port = subprocess.check_output([docker, "port", container, "5432/tcp"], text=True).strip().rsplit(":", 1)[1]
    for _ in range(100):
        ready = subprocess.run([docker, "exec", container, "pg_isready", "-U", "bot_rag", "-d", "bot_rag"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if ready.returncode == 0:
            break
        time.sleep(0.2)
    else:
        raise AssertionError("pgvector container did not become ready")
    providers = [ThreadingHTTPServer(("127.0.0.1", 0), Upstream) for _ in range(2)]
    for server in providers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    processes = []
    log_paths = []
    try:
        with contextlib.nullcontext(tempfile.mkdtemp(prefix="spring-full-chain-")) as temp_dir:
            temp = Path(temp_dir)
            main_db = temp / "accounts.db"
            bot_key = temp / "bot-key.bin"
            bot_key.write_bytes(os.urandom(32))
            gateway_port, bot_port, agent_port = free_port(), free_port(), free_port()
            gateway_config = temp / "gateway.json"
            gateway_config.write_text(json.dumps({
                "keys": [{"id": "alice", "ownerUserId": "smoke-owner", "secretEnv": "SMOKE_GATEWAY_KEY",
                          "enabled": True, "models": ["smoke-model", "review-model"], "requestsPerMinute": 40,
                          "maxRequestsTotal": 60}],
                "providers": [
                    {"id": "first", "baseUrl": f"http://127.0.0.1:{providers[0].server_port}/v1",
                     "apiKeyEnv": "SMOKE_PROVIDER_1_KEY", "enabled": True},
                    {"id": "second", "baseUrl": f"http://127.0.0.1:{providers[1].server_port}/v1",
                     "apiKeyEnv": "SMOKE_PROVIDER_2_KEY", "enabled": True}],
                "routes": [{"keyId": "alice", "model": "smoke-model", "candidates": [
                    {"provider": "first", "upstreamModel": "fail-native"},
                    {"provider": "second", "upstreamModel": "success-native"}]},
                    {"keyId": "alice", "model": "review-model", "candidates": [
                        {"provider": "second", "upstreamModel": "review-native"}]}]
            }), encoding="utf-8")
            sources = temp / "sources.json"
            sources.write_text("{}", encoding="utf-8")
            gateway_jar = ROOT / "spring-gateway" / "target" / "spring-gateway-0.1.0-SNAPSHOT.jar"
            bot_jar = ROOT / "spring-bot" / "target" / "spring-bot-0.1.0-SNAPSHOT.jar"
            assert gateway_jar.is_file() and bot_jar.is_file(), "Build both Spring jars first"
            gateway_env = os.environ.copy()
            gateway_env.update(SPRING_GATEWAY_PORT=str(gateway_port),
                               SPRING_GATEWAY_CONFIG_FILE=str(gateway_config),
                               SPRING_GATEWAY_USAGE_DB=str(temp / "usage.db"),
                               SMOKE_GATEWAY_KEY="smoke-gateway-key",
                               SMOKE_PROVIDER_1_KEY="provider-1-key", SMOKE_PROVIDER_2_KEY="provider-2-key")
            bot_env = os.environ.copy()
            bot_env.update(PORT=str(bot_port), BOT_DB_PATH=str(main_db),
                           BOT_MASTER_KEY_FILE=str(bot_key), AGENT_URL=f"http://127.0.0.1:{agent_port}",
                           AGENT_SERVICE_TOKEN="full-chain-agent-token", BOT_MODEL_SOURCES_FILE=str(sources),
                           BOT_ADMIN_USERNAME="alice", BOT_ADMIN_PASSWORD="test-password-long",
                           RAG_PG_JDBC_URL=f"jdbc:postgresql://127.0.0.1:{pg_port}/bot_rag",
                           RAG_PG_USER="bot_rag", RAG_PG_PASSWORD=pg_password,
                           RAG_VECTOR_DIMENSIONS="768" if local_embedding else "2",
                           RAG_RERANK_MODE=rerank_mode,
                           SMOKE_GATEWAY_KEY="smoke-gateway-key")
            agent_env = os.environ.copy()
            agent_env["AGENT_SERVICE_TOKEN"] = "full-chain-agent-token"
            agent_env["BOT_WORKSPACE_ROOT"] = str(temp / "workspaces")
            agent_env["AGENT_CHECKPOINT_ROOT"] = str(temp / "checkpoints")
            if os.environ.get("RAG_RERANK_CACHE_DIR"):
                agent_env["RAG_RERANK_CACHE_DIR"] = os.environ["RAG_RERANK_CACHE_DIR"]
            if local_embedding:
                agent_env.pop("RAG_EMBEDDING_BASE_URL", None)
                agent_env.pop("RAG_EMBEDDING_MODEL", None)
            else:
                agent_env["RAG_EMBEDDING_BASE_URL"] = f"http://127.0.0.1:{providers[1].server_port}/v1"
                agent_env["RAG_EMBEDDING_MODEL"] = "smoke-embedding"
            python = sys.executable
            for command, env, cwd, name, port in [
                (["java", "-jar", str(gateway_jar)], gateway_env, ROOT / "spring-gateway", "gateway", gateway_port),
                ([python, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(agent_port)],
                 agent_env, ROOT / "langgraph-agent", "agent", agent_port),
                (["java", "-jar", str(bot_jar)], bot_env, ROOT / "spring-bot", "bot", bot_port),
            ]:
                log_path = temp / f"{name}.log"
                log_paths.append(log_path)
                process = start(command, env, cwd, log_path)
                processes.append(process)
                wait_port(port, process)

            def restart_agent():
                processes[1].kill()
                processes[1].wait(timeout=10)
                process = start([python, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
                                 "--port", str(agent_port)], agent_env, ROOT / "langgraph-agent", temp / "agent.log")
                processes[1] = process
                with httpx.Client(trust_env=False, timeout=1) as probe:
                    for _ in range(100):
                        if process.poll() is not None:
                            raise AssertionError("Restarted Agent exited before becoming healthy")
                        try:
                            if probe.get(f"http://127.0.0.1:{agent_port}/healthz").status_code == 200:
                                return
                        except httpx.TransportError:
                            pass
                        time.sleep(0.1)
                raise AssertionError("Restarted Agent health endpoint did not respond")
            rerank_probe = httpx.post(f"http://127.0.0.1:{agent_port}/internal/rag/rerank",
                headers={"Authorization": "Bearer full-chain-agent-token"},
                json={"question": "What is the project mascot?",
                      "passages": ["The mascot is cobalt fox.", "The budget is 12 dollars."],
                      "mode": rerank_mode}, timeout=15)
            assert rerank_probe.status_code == 200, rerank_probe.text
            assert rerank_probe.json()["method"] == rerank_mode, rerank_probe.text
            assert rerank_probe.json()["order"] == [0, 1], rerank_probe.text
            with httpx.Client(base_url=f"http://127.0.0.1:{bot_port}", follow_redirects=False, timeout=10) as client:
                csrf = client.get("/api/csrf").json()
                login = client.post("/login", data={"username": "alice", "password": "test-password-long",
                                                     csrf["parameterName"]: csrf["token"]})
                assert login.status_code in (302, 303), login.text
                user_id = client.get("/api/me").json()["id"]
                assert user_id
                sources.write_text(json.dumps({user_id: [{"id": "account_pool",
                    "models": ["smoke-model", "review-model"], "baseUrl": f"http://127.0.0.1:{gateway_port}/v1",
                    "apiKeyEnv": "SMOKE_GATEWAY_KEY"}]}), encoding="utf-8")
                csrf = client.get("/api/csrf").json()
                headers = {csrf["headerName"]: csrf["token"]}
                directory = client.get("/api/bot-data/model-sources")
                assert directory.status_code == 200 and directory.json()[0]["models"] == ["smoke-model", "review-model"]
                assert "smoke-gateway-key" not in directory.text
                check_compaction(client, headers)
                check_tool_approval(client, headers, temp / "workspaces", user_id, restart_agent)
                bot = client.post("/api/bot-data/bots", headers=headers, json={
                    "name": "Smoke Agent", "defaultModel": "smoke-model", "modelSource": "account_pool",
                    "mode": "agent", "tools": ["calculate", "current_time", "convert_units",
                                                   "date_difference", "web_search"]})
                assert bot.status_code == 201, bot.text
                bot_id = bot.json()["id"]
                conversation = client.post(f"/api/bot-data/bots/{bot_id}/conversations", headers=headers,
                                           json={"title": "新对话"})
                assert conversation.status_code == 201, conversation.text
                conv_id = conversation.json()["id"]
                base = f"/api/bot-data/bots/{bot_id}/conversations/{conv_id}"
                assert client.get(base + "/turns/latest").status_code == 204
                chat = client.post(base + "/chat", headers=headers,
                                   json={"text": "What is 2 * 3?", "requestId": "full_chain_smoke_123456"})
                assert chat.status_code == 201, chat.text
                turn_id = chat.json()["id"]
                assert client.get(base + "/turns/latest").json()["id"] == turn_id
                for _ in range(150):
                    turn = client.get(base + f"/turns/{turn_id}").json()
                    if turn["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                assert turn["status"] == "done", turn
                assert client.get(base + "/turns/latest").json()["status"] == "done"
                messages = client.get(base + "/messages").json()
                tools = client.get(base + f"/turns/{turn_id}/tools").json()
                assert messages[-1]["role"] == "assistant" and messages[-1]["content"] == "Result 6", messages
                assert tools[0]["name"] == "calculate" and tools[0]["ok"] is True, tools
                assert client.get(f"/api/bot-data/bots/{bot_id}/conversations").json()[0]["title"] == "What is 2 * 3?"
                assert any(request["model"] == "fail-native" for _, request in Upstream.calls)
                assert any(request["model"] == "success-native" for _, request in Upstream.calls)
                conversion = client.post(base + "/chat", headers=headers,
                                         json={"text": "Convert 18 Celsius to Fahrenheit.",
                                               "requestId": "full_chain_convert_123"})
                assert conversion.status_code == 201, conversion.text
                conversion_id = conversion.json()["id"]
                for _ in range(150):
                    conversion_turn = client.get(base + f"/turns/{conversion_id}").json()
                    if conversion_turn["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                assert conversion_turn["status"] == "done", conversion_turn
                messages = client.get(base + "/messages").json()
                conversion_tools = client.get(base + f"/turns/{conversion_id}/tools").json()
                assert messages[-1]["role"] == "assistant" and "64.4 F" in messages[-1]["content"], messages[-1]
                assert conversion_tools[0]["name"] == "convert_units" and conversion_tools[0]["ok"] is True, conversion_tools
                remember_chat = client.post(base + "/chat", headers=headers,
                    json={"text": "记住：我偏好简洁回答", "requestId": "remember_tool_123456"})
                assert remember_chat.status_code == 201, remember_chat.text
                remember_id = remember_chat.json()["id"]
                for _ in range(150):
                    remember_turn = client.get(base + f"/turns/{remember_id}").json()
                    if remember_turn["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                assert remember_turn["status"] == "done", remember_turn
                remember_calls = client.get(base + f"/turns/{remember_id}/tools").json()
                assert any(call["name"] == "remember" and call["ok"] for call in remember_calls), remember_calls
                saved_memories = client.get(f"/api/bot-data/bots/{bot_id}/memories").json()
                assert len(saved_memories) == 1 and saved_memories[0]["content"] == "我偏好简洁回答", saved_memories
                auto_memory_id = saved_memories[0]["id"]
                assert client.delete(base, headers=headers).status_code == 204
                persisted = client.get(f"/api/bot-data/bots/{bot_id}/memories").json()
                assert persisted[0]["id"] == auto_memory_id and persisted[0]["sourceConversationId"] is None
                conversation = client.post(f"/api/bot-data/bots/{bot_id}/conversations", headers=headers,
                                           json={"title": "After deletion"})
                assert conversation.status_code == 201
                conv_id = conversation.json()["id"]
                base = f"/api/bot-data/bots/{bot_id}/conversations/{conv_id}"
                probe_conversation = client.post(f"/api/bot-data/bots/{bot_id}/conversations", headers=headers,
                                                  json={"title": "Cross-session memory"})
                assert probe_conversation.status_code == 201, probe_conversation.text
                probe_base = f"/api/bot-data/bots/{bot_id}/conversations/{probe_conversation.json()['id']}"
                probe = client.post(probe_base + "/chat", headers=headers,
                                    json={"text": "回答风格？", "requestId": "memory_probe_123456"})
                assert probe.status_code == 201, probe.text
                for _ in range(150):
                    probe_turn = client.get(probe_base + f"/turns/{probe.json()['id']}").json()
                    if probe_turn["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                assert probe_turn["status"] == "done", probe_turn
                assert any("我偏好简洁回答" in str(request.get("messages", "")) for _, request in Upstream.calls
                           if request.get("model") == "success-native")
                assert client.delete(f"/api/bot-data/bots/{bot_id}/memories/{auto_memory_id}", headers=headers).status_code == 204
                document = client.post(f"/api/bot-data/bots/{bot_id}/knowledge", headers=headers,
                                       files={"file": ("facts.txt", b"The project mascot is cobalt fox.", "text/plain")})
                assert document.status_code == 201, document.text
                if local_embedding:
                    assert document.json()["embeddingModel"] == "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
                doc_id = document.json()["id"]
                assert client.get(f"/api/bot-data/bots/{bot_id}/knowledge").json()[0]["id"] == doc_id
                rag = client.post(base + "/chat", headers=headers,
                                  json={"text": "What is the project mascot?", "requestId": "full_chain_rag_123456"})
                assert rag.status_code == 201, rag.text
                rag_id = rag.json()["id"]
                for _ in range(150):
                    rag_turn = client.get(base + f"/turns/{rag_id}").json()
                    if rag_turn["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                assert rag_turn["status"] == "done", rag_turn
                rag_messages = client.get(base + "/messages").json()
                assert rag_messages[-1]["content"] == "The mascot is cobalt fox [来源1].", rag_messages
                rag_sources = client.get(base + f"/turns/{rag_id}/sources").json()
                assert len(rag_sources) == 1 and rag_sources[0]["documentId"] == doc_id, rag_sources
                chunk = client.get(f"/api/bot-data/bots/{bot_id}/knowledge/{doc_id}/chunks/1").json()
                assert "cobalt fox" in chunk["text"]
                memory = client.post(f"/api/bot-data/bots/{bot_id}/memories", headers=headers,
                    json={"content": "My preferred project name is Agent Stdio.",
                          "sourceConversationId": conv_id, "sourceMessageId": rag_messages[-2]["id"]})
                assert memory.status_code == 201, memory.text
                memory_id = memory.json()["id"]
                assert client.get(f"/api/bot-data/bots/{bot_id}/memories").json()[0]["id"] == memory_id
                changed = client.put(f"/api/bot-data/bots/{bot_id}/memories/{memory_id}", headers=headers,
                                     json={"content": "My preferred project name is Agent Stdio 2."})
                assert changed.status_code == 200 and "Stdio 2" in changed.json()["content"]
                second_conv = client.post(f"/api/bot-data/bots/{bot_id}/conversations", headers=headers,
                                          json={"title": "Memory check"})
                assert second_conv.status_code == 201
                second_base = f"/api/bot-data/bots/{bot_id}/conversations/{second_conv.json()['id']}"
                assert client.get(f"/api/bot-data/bots/{bot_id}/memories").json()[0]["content"].endswith("Stdio 2.")
                memory_chat = client.post(second_base + "/chat", headers=headers,
                    json={"text": "What name did I ask you to remember?", "requestId": "memory_chat_123456"})
                assert memory_chat.status_code == 201, memory_chat.text
                for _ in range(150):
                    memory_turn = client.get(second_base + f"/turns/{memory_chat.json()['id']}").json()
                    if memory_turn["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                assert memory_turn["status"] == "done", memory_turn
                assert any("Agent Stdio 2" in str(request.get("messages", "")) for _, request in Upstream.calls
                           if request.get("model") == "success-native")
                assert client.delete(f"/api/bot-data/bots/{bot_id}/memories/{memory_id}", headers=headers).status_code == 204
                assert client.get(f"/api/bot-data/bots/{bot_id}/memories").json() == []
                wrong = client.post(f"/api/bot-data/bots/{bot_id}/knowledge", headers=headers,
                    files={"file": ("clause-730.txt", b"Clause 7.30 penalty is 99 percent.", "text/plain")})
                exact = client.post(f"/api/bot-data/bots/{bot_id}/knowledge", headers=headers,
                    files={"file": ("clause-73.txt", b"Clause 7.3 penalty is 5 percent.", "text/plain")})
                assert wrong.status_code == 201 and exact.status_code == 201, (wrong.text, exact.text)
                exact_id = exact.json()["id"]
                exact_chat = client.post(second_base + "/chat", headers=headers,
                    json={"text": "What is the penalty in clause 7.3?", "requestId": "exact_clause_123456"})
                assert exact_chat.status_code == 201, exact_chat.text
                for _ in range(150):
                    exact_turn = client.get(second_base + f"/turns/{exact_chat.json()['id']}").json()
                    if exact_turn["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                assert exact_turn["status"] == "done", exact_turn
                exact_sources = client.get(second_base + f"/turns/{exact_chat.json()['id']}/sources").json()
                assert exact_sources[0]["documentId"] == exact_id, exact_sources
                assert client.delete(f"/api/bot-data/bots/{bot_id}/knowledge/{exact_id}", headers=headers).status_code == 204
                assert client.delete(f"/api/bot-data/bots/{bot_id}/knowledge/{wrong.json()['id']}", headers=headers).status_code == 204
                assert any("cobalt fox" in str(request.get("messages", "")) for _, request in Upstream.calls
                           if request.get("model") == "success-native")
                stored = subprocess.check_output(["docker", "exec", container, "psql", "-U", "bot_rag",
                    "-d", "bot_rag", "-Atc", "SELECT count(*) FROM rag_chunks"], text=True).strip()
                assert stored == "1", stored
                replaced = client.post(f"/api/bot-data/bots/{bot_id}/knowledge/{doc_id}/replace",
                                       headers=headers, files={"file": ("facts-v2.txt", b"The mascot is silver owl.", "text/plain")})
                assert replaced.status_code == 200, replaced.text
                replacement_id = replaced.json()["id"]
                assert replacement_id != doc_id
                assert client.get(f"/api/bot-data/bots/{bot_id}/knowledge/{doc_id}/chunks/1").status_code == 404
                assert "silver owl" in client.get(f"/api/bot-data/bots/{bot_id}/knowledge/{replacement_id}/chunks/1").json()["text"]
                assert client.get(base + f"/turns/{rag_id}/sources").json()[0]["documentId"] == doc_id
                assert client.post(f"/api/bot-data/bots/{bot_id}/knowledge/{doc_id}/replace", headers=headers,
                                   files={"file": ("facts.txt", b"Anything", "text/plain")}).status_code == 404
                if local_embedding:
                    markdown = ("# Nginx deployment\n\n## Routing and transport\n\n"
                                "| Route | Target | Requirements |\n| --- | --- | --- |\n"
                                "| `/boost-bot/` | FastAPI | 512 connection cap and no buffering |\n")
                    md = client.post(f"/api/bot-data/bots/{bot_id}/knowledge", headers=headers,
                                     files={"file": ("routing.md", markdown.encode(), "text/markdown")})
                    assert md.status_code == 201, md.text
                    md_id = md.json()["id"]
                    md_chat = client.post(base + "/chat", headers=headers,
                                          json={"text": "What is the connection cap for /boost-bot/?",
                                                "requestId": "full_chain_markdown_123456"})
                    assert md_chat.status_code == 201, md_chat.text
                    md_turn_id = md_chat.json()["id"]
                    for _ in range(150):
                        md_turn = client.get(base + f"/turns/{md_turn_id}").json()
                        if md_turn["status"] in ("done", "error"):
                            break
                        time.sleep(0.1)
                    assert md_turn["status"] == "done", md_turn
                    md_sources = client.get(base + f"/turns/{md_turn_id}/sources").json()
                    assert any(source["documentId"] == md_id and "512 connection cap" in
                               client.get(f"/api/bot-data/bots/{bot_id}/knowledge/{md_id}/chunks/{source['ordinal']}").json()["text"]
                               for source in md_sources), md_sources
                    assert client.delete(f"/api/bot-data/bots/{bot_id}/knowledge/{md_id}", headers=headers).status_code == 204
                deleted = client.delete(f"/api/bot-data/bots/{bot_id}/knowledge/{replacement_id}", headers=headers)
                assert deleted.status_code == 204, deleted.text
                assert client.get(f"/api/bot-data/bots/{bot_id}/knowledge/{replacement_id}/chunks/1").status_code == 404
                assert client.get(base + f"/turns/{rag_id}/sources").json()[0]["documentId"] == doc_id
                after_delete = subprocess.check_output(["docker", "exec", container, "psql", "-U", "bot_rag",
                    "-d", "bot_rag", "-Atc", "SELECT count(*) FROM rag_chunks"], text=True).strip()
                assert after_delete == "0", after_delete
                member = client.post("/api/admin/users", headers=headers,
                                     json={"username": "bob", "password": "other-password-long"})
                assert member.status_code == 201, member.text
                with httpx.Client(base_url=f"http://127.0.0.1:{bot_port}", follow_redirects=False) as other:
                    other_csrf = other.get("/api/csrf").json()
                    other_login = other.post("/login", data={"username": "bob", "password": "other-password-long",
                                                               other_csrf["parameterName"]: other_csrf["token"]})
                    assert other_login.status_code in (302, 303)
                    other_csrf = other.get("/api/csrf").json()
                    assert other.get(f"/api/bot-data/bots/{bot_id}/knowledge").status_code == 404
                    assert other.get(base + f"/turns/{rag_id}/sources").status_code == 404
                    assert other.get(base + "/turns/latest").status_code == 404
                    assert other.get(f"/api/bot-data/bots/{bot_id}/memories").status_code == 404
                    assert other.post(f"/api/bot-data/bots/{bot_id}/knowledge/{doc_id}/replace",
                                      headers={other_csrf["headerName"]: other_csrf["token"]},
                                      files={"file": ("intruder.txt", b"Intruder", "text/plain")}).status_code == 404
                again = client.post(f"/api/bot-data/bots/{bot_id}/knowledge", headers=headers,
                                    files={"file": ("facts.txt", b"The project mascot is cobalt fox.", "text/plain")})
                assert again.status_code == 201, again.text
                invalid = client.post(base + "/chat", headers=headers,
                                      json={"text": "invalid citation test", "requestId": "full_chain_invalid_citation_123456"})
                assert invalid.status_code == 201, invalid.text
                invalid_id = invalid.json()["id"]
                for _ in range(150):
                    invalid_turn = client.get(base + f"/turns/{invalid_id}").json()
                    if invalid_turn["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                assert invalid_turn["status"] == "error", invalid_turn
                assert not any(message["content"] == "Unsupported [来源9]." for message in client.get(base + "/messages").json())
                bot_path = f"/api/bot-data/bots/{bot_id}"
                reviewer = client.post("/api/bot-data/bots", headers=headers, json={
                    "name": "Evidence reviewer", "systemPrompt": "Check the evidence carefully.",
                    "defaultModel": "review-model", "mode": "agent",
                })
                assert reviewer.status_code == 201, reviewer.text
                reviewer_id = reviewer.json()["id"]
                main_config = {"name": "Smoke Agent", "mode": "agent", "defaultModel": "smoke-model"}
                assert client.put(bot_path, headers=headers, json=main_config | {
                    "reviewBotId": bot_id,
                }).status_code == 400
                with httpx.Client(base_url=f"http://127.0.0.1:{bot_port}", follow_redirects=False) as other:
                    token = other.get("/api/csrf").json()
                    other.post("/login", data={"username": "bob", "password": "other-password-long",
                                               token["parameterName"]: token["token"]})
                    token = other.get("/api/csrf").json()
                    assert other.post("/api/bot-data/bots", headers={token["headerName"]: token["token"]},
                                      json=main_config | {"reviewBotId": reviewer_id}).status_code == 404
                configured = client.put(bot_path, headers=headers, json=main_config | {"reviewBotId": reviewer_id})
                assert configured.status_code == 200 and configured.json()["reviewBotId"] == reviewer_id
                assert client.post(bot_path + "/memories", headers=headers, json={
                    "content": "private-main-memory",
                }).status_code == 201
                for question, expected, review_ok in [
                    ("What is the mascot?", "Reviewed: the mascot is the cobalt fox [来源1].", True),
                    ("What is the mascot? review-failure", "The mascot is cobalt fox [来源1].", False),
                ]:
                    conversation = client.post(bot_path + "/conversations", headers=headers,
                                               json={"title": "Evidence review"})
                    assert conversation.status_code == 201, conversation.text
                    review_base = bot_path + "/conversations/" + conversation.json()["id"]
                    chat = client.post(review_base + "/chat", headers=headers, json={
                        "text": question, "requestId": secrets.token_hex(16),
                    })
                    assert chat.status_code == 201, chat.text
                    turn_path = review_base + "/turns/" + chat.json()["id"]
                    for _ in range(150):
                        state = client.get(turn_path).json()
                        if state["status"] in ("done", "error"):
                            break
                        time.sleep(0.1)
                    assert state["status"] == "done", state
                    assert client.get(review_base + "/messages").json()[-1]["content"] == expected
                    assert any(call["name"] == "bot_review" and call["ok"] == review_ok
                               for call in client.get(turn_path + "/tools").json())
                reviews = [request for _, request in Upstream.calls if request["model"] == "review-native"]
                assert len(reviews) == 2
                for call in reviews:
                    assert not call.get("tools")
                    assert "Check the evidence carefully." in call["messages"][0]["content"]
                    evidence = json.loads(call["messages"][1]["content"])
                    assert "cobalt fox" in evidence["evidence"] and "cobalt fox" in evidence["draft"]
                    assert "private-main-memory" not in evidence["evidence"]
                assert client.delete("/api/bot-data/bots/" + reviewer_id, headers=headers).status_code == 204
                assert client.get(bot_path).json()["reviewBotId"] is None
                assert client.delete(f"/api/bot-data/bots/{bot_id}", headers=headers).status_code == 204
                after_bot_delete = subprocess.check_output([docker, "exec", container, "psql", "-U", "bot_rag",
                    "-d", "bot_rag", "-Atc", "SELECT count(*) FROM rag_documents"], text=True).strip()
                assert after_bot_delete == "0", after_bot_delete
                print("PASS: document upload -> embedding -> retrieval -> cited answer and source")
                print(f"PASS: RAG rerank mode {rerank_mode}")
                print("PASS: atomic replacement creates a new document ID and invalid citations fail")
                print("PASS: another user cannot read Bot documents or turn sources")
                print("PASS: deleting a Bot removes its pgvector documents")
                print("PASS: reviewer routing, scoped evidence, fallback and ownership")
                print("PASS: Spring login/Bot -> LangGraph calculate/conversion -> Spring gateway failover -> saved replies")
    except Exception:
        for log_path in log_paths:
            print(f"--- {log_path.name} (last 40 lines) ---", file=sys.stderr)
            if log_path.exists():
                print("\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]),
                      file=sys.stderr)
        print(f"mock provider requests: {len(Upstream.calls)}", file=sys.stderr)
        raise
    finally:
        for process in reversed(processes):
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for server in providers:
            server.shutdown()
            server.server_close()
        subprocess.run([docker, "stop", container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(20):
            try:
                shutil.rmtree(temp_dir)
                break
            except PermissionError:
                time.sleep(0.25)


if __name__ == "__main__":
    main()
