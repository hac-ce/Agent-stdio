# 上下文 token 预算（2026-12-14）

## 改了什么

- 旧做法：Spring 按 `UTF-8 字节数 / 3` 估算 token，再裁剪历史。
- 新做法：Spring 把检索片段、记忆、规则和候选历史发给 `POST /internal/context/fit`，由 Python 用目标模型的分词器（`token_budget.py`）计数，从最新消息往前保留，返回保留条数；随后才决定是否做滚动摘要。需要压缩时为摘要预留 4000 token。
- 分词器不可用或 Python 服务超时时，Spring 回退到旧估算，不会让一轮对话失败。

## 测量

同一句中文：字节估算 19 token，DeepSeek 分词器 11 token。

固定语料上“字节估算 / 真实 token”比值：

| 分词器 | 中文 | 英文 |
| --- | --- | --- |
| DeepSeek-V3 | 1.37 | 1.44 |
| o200k_base | 1.26 | 1.50 |

即旧估算会多算 26%~50%，预算被白白浪费。

历史保留条数（DeepSeek，12k 预算，历史上限 20 条，`evaluate_context_budget.py`）：

| 每条消息长度 | 中文 旧→新 | 英文 旧→新 | 中英混合 旧→新 |
| --- | --- | --- | --- |
| 约 650 字 | 20 → 20 | 20 → 20 | 20 → 20 |
| 约 1250 字 | 10 → 10 | 20 → 20 | 14 → 20（实际 token 7107 → 9637） |
| 约 1900 字 | 7 → 7 | 13 → 20（7664 → 10564） | 9 → 10 |

结论要如实说：普通长度的聊天被 20 条上限卡住，新旧一样；只有长消息（尤其英文、混合内容）才多保留历史，中文长消息在这组数据里没有变化。好处主要是计数准确、预算可解释，不应写成“显著提升长对话记忆”。“更多历史是否带来更好回答”需要真实模型做端到端评测，尚未测量。

## 复现

```powershell
.\.venv\Scripts\python.exe .\langgraph-agent\evaluate_context_budget.py --model deepseek-chat --paragraphs-per-message 6
.\.venv\Scripts\python.exe -m unittest discover -s langgraph-agent -p "test_*.py"
```
