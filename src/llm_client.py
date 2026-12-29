# -*- coding: utf-8 -*-
"""OpenAI 兼容 LLM 客户端（零第三方依赖，urllib 直连）

- 读取 config.json：base_url / api_key / model / temperature / max_tool_steps
- chat(messages, tools) -> 助手消息（content 或 tool_calls）
- 统计 token 用量与请求耗时，写入 trace
"""
import json
import os
import time
import urllib.error
import urllib.request

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def load_config():
    path = os.path.join(ROOT, "config.json")
    if not os.path.exists(path):
        raise FileNotFoundError(
            "未找到 config.json。请复制 config.example.json 为 config.json 并填入你的 OpenAI 兼容端点信息。")
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("base_url", "api_key", "model"):
        if not cfg.get(key) or "你的" in str(cfg.get(key)) or "sk-xxx" in str(cfg.get(key)):
            raise ValueError(f"config.json 中 {key} 尚未填写有效值")
    cfg.setdefault("temperature", 0.3)
    cfg.setdefault("max_tool_steps", 6)
    cfg.setdefault("request_timeout_sec", 60)
    return cfg


class LLMClient:
    def __init__(self, config=None):
        self.cfg = config or load_config()
        self.url = self.cfg["base_url"].rstrip("/") + "/chat/completions"
        self.usage = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "elapsed_sec": 0.0}

    @staticmethod
    def _normalize_messages(messages):
        """部分厂商只接受首条 system 消息：把后续 system 消息转换为带标记的 user 消息，
        保持时序语义（约束注入/守护层修正反馈都发生在对话中后段）。"""
        out, seen_system = [], False
        for m in messages:
            if m["role"] == "system" and not seen_system:
                out.append(m)
                seen_system = True
            elif m["role"] == "system":
                out.append({"role": "user", "content": "[内部系统消息，非用户发言] " + m["content"]})
            else:
                out.append(m)
        return out

    def chat(self, messages, tools=None, temperature=None):
        payload = {
            "model": self.cfg["model"],
            "messages": self._normalize_messages(messages),
            "temperature": self.cfg["temperature"] if temperature is None else temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.cfg['api_key']}"})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=self.cfg["request_timeout_sec"]) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:500]
            raise RuntimeError(f"LLM 请求失败 HTTP {e.code}: {detail}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"无法连接 LLM 端点（检查 base_url/网络）: {e.reason}") from e
        elapsed = time.time() - t0
        self.usage["requests"] += 1
        self.usage["elapsed_sec"] += elapsed
        u = data.get("usage") or {}
        self.usage["prompt_tokens"] += u.get("prompt_tokens", 0) or 0
        self.usage["completion_tokens"] += u.get("completion_tokens", 0) or 0
        choice = data["choices"][0]
        return {
            "content": choice["message"].get("content"),
            "tool_calls": choice["message"].get("tool_calls") or [],
            "finish_reason": choice.get("finish_reason"),
            "elapsed_sec": round(elapsed, 2),
        }
