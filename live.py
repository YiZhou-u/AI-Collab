import json
import os
import queue
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGY = Path(os.environ.get('LOCALAPPDATA', '')) / 'agy/bin/agy.exe'
CODEX = shutil.which('codex.cmd') or shutil.which('codex') or 'codex'
CODEX_JS = Path(os.environ.get('APPDATA', '')) / 'npm/node_modules/@openai/codex/bin/codex.js'
CODEX_COMMAND = [shutil.which('node'), str(CODEX_JS)] if CODEX_JS.is_file() and shutil.which('node') else [str(CODEX)]
CODEX_MODEL = os.environ.get('COLLAB_CODEX_MODEL', 'gpt-6-luna')
events = []
lock = threading.Lock()
running = False


def emit(who, kind, message):
    with lock:
        events.append(dict(id=len(events), time=time.strftime('%H:%M:%S'), who=who, kind=kind, message=message))


def invoke(who, prompt):
    if who == 'Codex':
        args = CODEX_COMMAND + ['exec', '--skip-git-repo-check', '--json', '--sandbox', 'read-only', '-m', CODEX_MODEL, prompt]
    else:
        args = [str(AGY), '--print', prompt, '--output-format', 'stream-json', '--print-timeout', '120s']
    emit(who, 'start', '开始执行')
    proc = subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding='utf-8', errors='replace', bufsize=1)
    def read_errors():
        for line in proc.stderr:
            if line.strip() and ' WARN ' not in line and not line.startswith(('WARNING:', '- To ', 'Reading additional')):
                emit(who, 'log', line.strip())
    thread = threading.Thread(target=read_errors, daemon=True)
    thread.start()
    answer = []
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            emit(who, 'log', line)
            continue
        if who == 'Codex':
            obj = item.get('item', {})
            if item.get('type') == 'item.completed' and obj.get('type') == 'agent_message':
                msg = obj.get('text', '')
                answer.append(msg)
                emit(who, 'message', msg)
            elif item.get('type') in ('error', 'turn.failed'):
                emit(who, 'log', line)
        else:
            typ = item.get('event', '')
            if typ == 'step_update':
                step = item.get('step_update', {})
                delta = step.get('text_delta', '')
                if step.get('step_type') == 'agent_response' and delta:
                    emit(who, 'delta', delta)
            elif typ == 'result':
                result = item.get('result', {})
                if isinstance(result, dict) and result.get('response'):
                    answer.append(result['response'])
                elif isinstance(result, str):
                    answer.append(result)
    code = proc.wait()
    thread.join(timeout=2)
    emit(who, 'end', f'进程结束，退出码 {code}')
    if code:
        raise RuntimeError(f'{who} 执行失败，请查看日志')
    if not answer:
        raise RuntimeError(f'{who} 未返回可识别的回复，请查看日志')
    return '\n'.join(answer)


def collaborate(topic):
    global running
    try:
        emit('你', 'message', topic)
        first = invoke('Codex', '请就以下问题提出简洁方案，只讨论，不修改文件。\n' + topic)
        emit('转交', 'log', 'Codex 的方案已交给 Antigravity')
        second = invoke('Antigravity', '请独立审阅 Codex 的方案，指出建议和遗漏。只讨论，不修改文件。\n问题：\n' + topic + '\n方案：\n' + first)
        emit('转交', 'log', 'Antigravity 的意见已交回 Codex')
        invoke('Codex', '请结合另一位助手的反馈给出最终建议。只讨论，不修改文件。\n问题：\n' + topic + '\n原方案：\n' + first + '\n反馈：\n' + second)
    except Exception as exc:
        emit('系统', 'error', str(exc))
    finally:
        with lock:
            running = False
        emit('系统', 'end', '协作结束')


PAGE = r'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AI 实时协作</title>
<style>body{font:16px system-ui,sans-serif;background:#101722;color:#e5edf8;margin:0}main{max-width:900px;margin:auto;padding:30px 20px}h1{margin:0 0 8px}p{color:#aabbd0}form,article{background:#1a2534;border:1px solid #304157;border-radius:12px;padding:16px;margin:14px 0}textarea{box-sizing:border-box;width:100%;height:90px;background:#101722;color:inherit;border:1px solid #445873;border-radius:8px;padding:12px;font:inherit}button{background:#76b7ff;color:#102034;border:0;border-radius:8px;padding:10px 20px;font:inherit;cursor:pointer;margin-top:10px}button:disabled{opacity:.5}header{display:flex;align-items:center;justify-content:space-between}small{color:#aabbd0}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;margin:10px 0 0}.Codex{border-left:4px solid #62a9ff}.Antigravity{border-left:4px solid #bc90ff}.系统,.转交{border-left:4px solid #8999ac}.error{border-color:#f47777}#status{color:#87d8b6}</style>
<main><h1>AI 实时协作</h1><p>Codex → Antigravity → Codex · 本机协作记录</p><form id="form"><textarea id="topic" placeholder="输入需要两位 AI 讨论的问题" required maxlength="12000"></textarea><button id="send">开始协作</button> <small id="status">连接中</small></form><section id="feed"></section></main>
<script>let cursor=0;const feed=document.querySelector('#feed'),statusEl=document.querySelector('#status'),btn=document.querySelector('#send');async function refresh(){try{let r=await fetch('/api/events?after='+cursor);let data=await r.json();for(const e of data.events){let a=document.createElement('article');a.className=e.who+' '+e.kind;let h=document.createElement('header'),b=document.createElement('strong'),s=document.createElement('small'),p=document.createElement('pre');b.textContent=e.who+' · '+e.kind;s.textContent=e.time;p.textContent=e.message;h.append(b,s);a.append(h,p);feed.append(a);cursor=e.id+1;a.scrollIntoView({block:'nearest'});}statusEl.textContent=data.running?'协作运行中':'已连接 · 空闲';btn.disabled=data.running;}catch(e){statusEl.textContent='连接中断';} }document.querySelector('#form').onsubmit=async e=>{e.preventDefault();btn.disabled=true;try{let r=await fetch('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({topic:document.querySelector('#topic').value})});if(!r.ok)throw Error(await r.text());await refresh();}catch(err){statusEl.textContent=err.message;btn.disabled=false;}};refresh();setInterval(refresh,800);</script></html>'''


PAGE = PAGE.replace("let a=document.createElement('article');", "if(e.kind==='delta' && feed.lastElementChild?.dataset.speaker===e.who && feed.lastElementChild?.dataset.kind==='delta'){feed.lastElementChild.querySelector('pre').textContent+=e.message;cursor=e.id+1;continue;}let a=document.createElement('article');a.dataset.speaker=e.who;a.dataset.kind=e.kind;")


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, content_type):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.end_headers()
        self.wfile.write(body.encode('utf-8'))

    def do_GET(self):
        if self.path == '/':
            return self.reply(200, PAGE, 'text/html; charset=utf-8')
        if self.path.startswith('/api/events'):
            try:
                after = int(self.path.partition('after=')[2] or 0)
            except ValueError:
                after = 0
            with lock:
                body = json.dumps(dict(events=events[max(0, after):], running=running), ensure_ascii=False)
            return self.reply(200, body, 'application/json; charset=utf-8')
        self.reply(404, 'Not found', 'text/plain')

    def do_POST(self):
        global running
        if self.path != '/api/run':
            return self.reply(404, 'Not found', 'text/plain')
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 50000:
                raise ValueError()
            topic = json.loads(self.rfile.read(size))['topic'].strip()
            if not topic or len(topic) > 12000:
                raise ValueError()
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.reply(400, '请输入有效问题', 'text/plain; charset=utf-8')
        with lock:
            if running:
                return self.reply(409, '已有协作正在运行', 'text/plain; charset=utf-8')
            running = True
        threading.Thread(target=collaborate, args=(topic,), daemon=True).start()
        self.reply(202, '{}', 'application/json')

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    print('AI collaboration: http://127.0.0.1:8765', flush=True)
    ThreadingHTTPServer(('127.0.0.1', 8765), Handler).serve_forever()
