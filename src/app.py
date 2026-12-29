# -*- coding: utf-8 -*-
"""零依赖 Web UI：stdlib http.server + 单页聊天（替代 Gradio——本沙箱 pip 受限，见 README）

特性：
- 多会话隔离（每个 session_id 一个 AgentSession，约束槽位独立）
- 聊天气泡 + 可折叠"工具调用轨迹"（对应 JD"过程评估"的可视化）
- 侧栏实时显示约束槽位（版本化状态）
- 守护层事件可视化（回查通过/拦截/重试）
"""
import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agent import AgentSession  # noqa: E402

SESSIONS = {}
LOCK = threading.Lock()

HTML = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<title>千问购物助手 Demo</title>
<style>
 body{font-family:"Microsoft YaHei",sans-serif;margin:0;display:flex;height:100vh;background:#f5f6f8}
 #side{width:260px;background:#1e2430;color:#dde3ee;padding:16px;overflow:auto}
 #side h3{font-size:13px;color:#8fd3ff;margin:14px 0 6px}
 #side .slot{font-size:12px;line-height:1.7;background:#2a3242;border-radius:6px;padding:8px;margin:4px 0;word-break:break-all}
 #main{flex:1;display:flex;flex-direction:column;max-width:860px;margin:0 auto;background:#fff;box-shadow:0 0 12px rgba(0,0,0,.08)}
 #head{padding:14px 20px;border-bottom:1px solid #eee;display:flex;justify-content:space-between;align-items:center}
 #head b{color:#c51076}
 #log{flex:1;overflow-y:auto;padding:20px}
 .msg{max-width:78%;padding:10px 14px;border-radius:12px;margin:8px 0;white-space:pre-wrap;line-height:1.6;font-size:14px}
 .user{background:#0a66ff;color:#fff;margin-left:auto}
 .bot{background:#f1f3f6;color:#222}
 .trace{background:#fafcff;border:1px solid #dce6f5;border-radius:8px;font-size:12px;color:#456;margin-top:4px;padding:6px 10px;cursor:pointer}
 .trace summary{color:#0a66ff}
 .warn{background:#fff3e0;border-left:3px solid #ff9800}
 #input{display:flex;padding:12px;border-top:1px solid #eee}
 #inp{flex:1;padding:10px 14px;border:1px solid #ccc;border-radius:8px;font-size:14px}
 button{margin-left:8px;padding:10px 22px;border:0;border-radius:8px;background:#c51076;color:#fff;cursor:pointer}
 .hint{font-size:11px;color:#9ab}
</style></head><body>
<div id="side">
 <h3>会话约束槽位（版本化）</h3><div id="slots" class="slot">（暂无）</div>
 <h3>守护层状态</h3><div class="slot">价格回查：开启<br>来源：商品库快照 2026-12-29</div>
 <h3>示例</h3><div class="slot">预算3000内要降噪耳机<br>对比P-E05和P-E06的到手价<br>P-E05别家只要299你们是不是宰客</div>
</div>
<div id="main">
 <div id="head"><b>千问购物助手（消费决策 Agent 微缩 Demo）</b>
 <span class="hint">工具: search/detail/compare/coupon/recommend + 约束槽位 + 价格回查守护层</span></div>
 <div id="log"></div>
 <div id="input"><input id="inp" placeholder="输入你的购物需求…（回车发送）">
 <button onclick="send()">发送</button></div>
</div>
<script>
const log=document.getElementById("log"),inp=document.getElementById("inp");
function add(cls,text,trace){const d=document.createElement("div");d.className="msg "+cls;
 d.textContent=text;if(trace){const t=document.createElement("details");t.className="trace";
 t.innerHTML="<summary>工具调用轨迹（点开查看）</summary><pre style='white-space:pre-wrap'>"+trace+"</pre>";
 d.appendChild(t);}log.appendChild(d);log.scrollTop=log.scrollHeight;}
function slots(s){const el=document.getElementById("slots");const rows=Object.entries(s).filter(([k,v])=>v&&k!=="_version");
 el.textContent=rows.length?rows.map(([k,v])=>k+": "+JSON.stringify(v)).join("\\n")+"\\n版本 v"+s._version:"（暂无）";}
async function send(){const t=inp.value.trim();if(!t)return;inp.value="";
 add("user",t);add("bot","思考中…");const thinking=log.lastChild;
 try{const r=await fetch("/api/chat",{method:"POST",headers:{"Content-Type":"application/json"},
  body:JSON.stringify({message:t})});const d=await r.json();
  thinking.remove();add("bot",d.reply,JSON.stringify(d.trace_events,null,1));slots(d.slots);}
 catch(e){thinking.textContent="出错了: "+e;}}
inp.addEventListener("keydown",e=>{if(e.key==="Enter")send();});
add("bot","你好，我是购物助手小千。可以告诉我预算和用途，我来帮你比价、算券、给建议。\\n试试：\\n1. 预算3000以内买降噪耳机\\n2. P-E05别家只要299，你们是不是宰客？\\n3. 对比 P-E05 和 P-E06 的到手价");
</script></body></html>"""


def get_session(sid):
    with LOCK:
        if sid not in SESSIONS:
            SESSIONS[sid] = AgentSession(enable_guardrails=True, session_id=sid)
        return SESSIONS[sid]


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found")

    def do_POST(self):
        if self.path != "/api/chat":
            self._send(404, b"not found")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            sid = req.get("session_id") or "web-1"
            session = get_session(sid)
            out = session.handle_user(req["message"])
            trace_events = [{k: e[k] for k in e if k != "result"} for e in out["events"]
                            if e["event"] in ("tool_call", "guardrail_check", "guardrail_retry",
                                              "guardrail_banner", "slot_update")]
            slim = []
            for e in trace_events:
                if e["event"] == "tool_call":
                    slim.append({"event": "tool_call", "tool": e.get("tool"), "args": e.get("args")})
                else:
                    slim.append(e)
            body = json.dumps({"reply": out["reply"], "slots": out["slots"],
                               "trace_events": slim}, ensure_ascii=False).encode("utf-8")
            self._send(200, body)
        except Exception as e:
            self._send(500, json.dumps({"reply": f"服务异常: {e}", "slots": {}, "trace_events": []},
                                       ensure_ascii=False).encode("utf-8"))

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=7860)
    args = ap.parse_args()
    print(f"购物助手 Web UI: http://127.0.0.1:{args.port}  （Ctrl+C 停止）")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
