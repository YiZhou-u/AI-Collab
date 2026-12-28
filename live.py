import errno
import json
from itertools import count
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
AGY_INSTALL = Path(os.environ.get('LOCALAPPDATA', '')) / 'agy/bin/agy.exe'
AGY = AGY_INSTALL if AGY_INSTALL.is_file() else shutil.which('agy')
CODEX = shutil.which('codex.cmd') or shutil.which('codex') or 'codex'
CODEX_JS = Path(os.environ.get('APPDATA', '')) / 'npm/node_modules/@openai/codex/bin/codex.js'
CODEX_COMMAND = [shutil.which('node'), str(CODEX_JS)] if CODEX_JS.is_file() and shutil.which('node') else [str(CODEX)]
CODEX_MODEL = os.environ.get('COLLAB_CODEX_MODEL', '').strip()
MODEL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,149}')
model_lock = threading.Lock()
model_catalog = {'codex': [], 'agy': []}
model_errors = {}
model_loading = False
model_checked = 0
events = []
lock = threading.Lock()
running = False
stopping = False
active_process = None
interventions = []


def read_codex_models():
    codex_dir = Path(os.environ.get('CODEX_HOME') or (Path.home() / '.codex'))
    try:
        data = json.loads((codex_dir / 'models_cache.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        data = {}
    models = {
        item['slug']: item.get('display_name') or item['slug']
        for item in data.get('models', [])
        if item.get('visibility') == 'list' and MODEL_ID.fullmatch(item.get('slug', ''))
    }
    if MODEL_ID.fullmatch(CODEX_MODEL):
        models.setdefault(CODEX_MODEL, CODEX_MODEL)
    return models


def read_agy_models():
    if not AGY:
        raise RuntimeError('找不到 Antigravity CLI')
    result = subprocess.run([str(AGY), 'models'], stdin=subprocess.DEVNULL, capture_output=True,
                            encoding='utf-8', errors='replace', timeout=90, check=True)
    models = {}
    for line in result.stdout.splitlines():
        model_id, sep, label = line.strip().partition('\t')
        if sep and MODEL_ID.fullmatch(model_id):
            models[model_id] = label.strip() or model_id
    if not models:
        raise RuntimeError('Antigravity 未返回模型列表')
    return models


def update_models():
    global model_loading, model_checked
    for provider, read in (('codex', read_codex_models), ('agy', read_agy_models)):
        try:
            entries = read()
            with model_lock:
                model_catalog[provider] = [dict(id=key, label=label) for key, label in entries.items()]
                model_errors.pop(provider, None)
                if not entries:
                    model_errors[provider] = '暂无本地模型列表'
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            with model_lock:
                model_errors[provider] = ('模型列表请求超时' if isinstance(exc, subprocess.TimeoutExpired)
                                          else '模型列表读取失败')
    with model_lock:
        model_checked = time.monotonic()
        model_loading = False


def get_models(refresh=False):
    global model_loading
    with model_lock:
        if not model_loading and (refresh or not model_checked or time.monotonic() - model_checked >= 300):
            model_loading = True
            threading.Thread(target=update_models, daemon=True).start()
        codex_ids = {entry['id'] for entry in model_catalog['codex']}
        preferred_codex = CODEX_MODEL or ('gpt-6-luna' if 'gpt-6-luna' in codex_ids else '')
        return dict(models=model_catalog.copy(), errors=model_errors.copy(), loading=model_loading,
                    defaults={'codex': preferred_codex, 'agy': ''})


def append_event(who, kind, message):
    events.append(dict(id=len(events), time=time.strftime('%H:%M:%S'), who=who, kind=kind, message=message))


def emit(who, kind, message):
    with lock:
        if not stopping:
            append_event(who, kind, message)


class ConversationStopped(Exception):
    pass


def stop_conversation():
    global stopping
    with lock:
        if not running or stopping:
            return
        stopping = True
        append_event('系统', 'log', '正在结束对话…')
        process = active_process
        if process is None or process.poll() is not None:
            return
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass


def invoke(who, prompt, model):
    global active_process
    if who == 'Codex':
        args = CODEX_COMMAND + ['exec', '--skip-git-repo-check', '--json', '--sandbox', 'read-only']
        if model:
            args += ['-m', model]
    else:
        if not AGY:
            raise RuntimeError('找不到 Antigravity CLI，请安装并登录 agy 后重试。')
        args = [str(AGY), '--no-server', '--output-format', 'stream-json', '--print-timeout', '120s']
        if model:
            args += ['--model', model]
        args += ['--print']
    with lock:
        if stopping:
            raise ConversationStopped
        seen = len(interventions)
        if seen:
            notes = '\n'.join(f'{index}. {note}' for index, note in enumerate(interventions, 1))
            prompt += '\n\n用户在对话中的补充（以最新要求为准）：\n' + notes
        proc = subprocess.Popen([*args, prompt], cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding='utf-8', errors='replace', bufsize=1)
        active_process = proc
        append_event(who, 'start', f'开始执行 · {model or "CLI 默认模型"}')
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
    with lock:
        active_process = None
        if stopping:
            raise ConversationStopped
    emit(who, 'end', f'进程结束，退出码 {code}')
    if code:
        raise RuntimeError(f'{who} 执行失败，请查看日志')
    if not answer:
        raise RuntimeError(f'{who} 未返回可识别的回复，请查看日志')
    return '\n'.join(answer), seen


def agrees(reply):
    return reply.rstrip().splitlines()[-1:] == ['议决：同意']


def collaborate(topic, codex_model, agy_model, max_rounds=3, first='codex'):
    global running, stopping, active_process
    rules = (
        '只讨论，不修改文件。每次简明列出当前完整方案、理由和仍待解决的分歧，以便下一轮接续。'
        '如果你接受对方的方案，并且没有会改变结论的新条件、修改或待解决的问题，'
        '最后单独写一行“议决：同意”。否则说明具体分歧或修改，并在最后单独写“议决：继续”。'
    )
    try:
        emit('你', 'message', topic)
        lead, peer = ('Codex', codex_model), ('Antigravity', agy_model)
        if first == 'agy':
            lead, peer = peer, lead
        emit('系统', 'log', f'{lead[0]} 提案 · {peer[0]} 审阅 · {lead[0]} 回应')
        proposal, _ = invoke(lead[0], '提出一个可供讨论的初案，说明假设和需要对方审阅的问题。只讨论，不修改文件。\n' + topic, lead[1])
        for number in count(1):
            progress = f'第 {number} 轮' if max_rounds is None else f'第 {number}/{max_rounds} 轮'
            emit('系统', 'log', progress + '讨论')
            context = f'{progress}。问题：\n{topic}\n当前方案：\n{proposal}\n'
            review, review_seen = invoke(peer[0], context + '请独立审阅当前方案。' + rules, peer[1])
            proposal, reply_seen = invoke(lead[0], context + '审阅意见：\n' + review + '\n请回应审阅意见并给出本轮结论。' + rules, lead[1])
            with lock:
                if stopping:
                    raise ConversationStopped
                latest = len(interventions)
                consensus = agrees(review) and agrees(proposal) and review_seen == reply_seen == latest
                if consensus or number == max_rounds:
                    reason = '双方同意当前方案' if consensus else '已达轮数上限，双方尚未共同确认'
                    if latest > reply_seen:
                        reason += '。最后一条回复生成期间收到的补充尚未处理'
                    append_event('系统', 'end', f'第 {number} 轮结束 · {reason}')
                    running = False
                    return
    except ConversationStopped:
        pass
    except Exception as exc:
        emit('系统', 'error', str(exc))
    with lock:
        append_event('系统', 'end', '对话已提前结束' if stopping else '协作结束')
        active_process = None
        running = stopping = False


PAGE = r'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AI 实时协作</title>
<style>
  body { font: 16px system-ui, sans-serif; background: #101722; color: #e5edf8; margin: 0; }
  main { box-sizing: border-box; max-width: 940px; height: 100vh; height: 100dvh;
    margin: auto; padding: 16px 20px max(12px, env(safe-area-inset-bottom));
    display: grid; grid-template-rows: auto minmax(0, 1fr) auto; gap: 12px; }
  h1 { margin: 0 0 4px; }
  p, small { color: #aabbd0; }
  .page-heading p { margin: 0; }
  #feed { overflow-y: auto; overscroll-behavior: contain; scrollbar-gutter: stable; padding-right: 4px; }
  form, article { background: #1a2534; border: 1px solid #304157; border-radius: 12px; padding: 12px; }
  article + article { margin-top: 10px; }
  textarea { box-sizing: border-box; width: 100%; height: 76px; max-height: 25dvh; resize: vertical;
    background: #101722; color: inherit; border: 1px solid #445873; border-radius: 8px; padding: 10px; font: inherit; }
  .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 6px; }
  .model-controls { display: flex; flex-wrap: wrap; align-items: end; gap: 8px 12px; margin-top: 6px; }
  .model-controls label { flex: 1 1 180px; min-width: 0; color: #c5d5e8; font-size: .875rem; }
  .model-controls select, .model-controls input { box-sizing: border-box; display: block; width: 100%; margin-top: 4px; padding: 6px;
    font: inherit; color: #e5edf8; background: #101722; border: 1px solid #445873; border-radius: 6px; }
  #refresh-models { padding: 6px 10px; font-size: .875rem; }
  #model-summary { display: block; margin-top: 6px; }
  button { background: #76b7ff; color: #102034; border: 0; border-radius: 8px;
    padding: 10px 16px; font: inherit; cursor: pointer; }
  button:disabled { opacity: .5; }
  article header { display: flex; align-items: center; justify-content: space-between; }
  pre { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; margin: 10px 0 0; }
  .Codex { border-left: 4px solid #62a9ff; }
  .Antigravity { border-left: 4px solid #bc90ff; }
  .系统, .转交 { border-left: 4px solid #8999ac; }
  .error { border-color: #f47777; }
  #status { color: #87d8b6; }
  #error { margin: 8px 0 0; }
  #error:empty { margin: 0; }
  @media (max-width: 520px) { main { padding-inline: 10px; } h1 { font-size: 1.5rem; } }
</style>
<main>
  <header class="page-heading">
    <h1>AI 实时协作</h1>
    <p>Codex 与 Antigravity 逐轮讨论</p>
  </header>
  <section id="feed" aria-label="交流记录" tabindex="0"></section>
  <form id="form">
    <textarea id="topic" aria-label="问题或补充" required maxlength="12000"></textarea>
    <div class="model-controls">
      <label>Codex 模型 <select id="codex-model"></select></label>
      <label>Antigravity 模型 <select id="agy-model"></select></label>
      <label>讨论顺序 <select id="first-speaker"><option value="codex">Codex 先提案</option><option value="agy">Antigravity 先提案</option></select></label>
      <label>最大轮数（留空不限） <input id="round-limit" type="number" min="1" max="100" step="1" value="3" placeholder="不限轮数"></label>
      <button id="refresh-models" type="button">刷新模型</button>
    </div>
    <small id="model-summary" role="status">正在读取模型列表…</small>
    <div class="actions">
      <button id="send">开始协作</button>
      <button id="stop" type="button" hidden style="background:#ffaeae">结束对话</button>
      <small id="status" role="status">连接中</small>
    </div>
    <p id="error" role="alert"></p>
  </form>
</main>
<script>
const form = document.querySelector('#form');
const topic = document.querySelector('#topic');
const send = document.querySelector('#send');
const stop = document.querySelector('#stop');
const status = document.querySelector('#status');
const error = document.querySelector('#error');
const feed = document.querySelector('#feed');
const modelSelects = {
  codex: document.querySelector('#codex-model'),
  agy: document.querySelector('#agy-model')
};
const refreshModels = document.querySelector('#refresh-models');
const modelSummary = document.querySelector('#model-summary');
let cursor = 0;
let running = false;
let stopping = false;
let connected = false;
let sending = false;
let refreshing = false;
let modelsReady = false;
let modelRequestPending = false;

async function loadModels(force = false) {
  refreshModels.disabled = true;
  modelRequestPending = true;
  try {
    const response = await fetch('/api/models' + (force ? '?refresh=1' : ''), {cache: 'no-store'});
    if (!response.ok) throw Error();
    const data = await response.json();
    for (const provider of ['codex', 'agy']) {
      const select = modelSelects[provider];
      const previous = select.dataset.initialized ? select.value : data.defaults[provider];
      select.replaceChildren(new Option('使用 CLI 默认模型', ''));
      for (const model of data.models[provider]) {
        select.add(new Option(model.label, model.id));
      }
      select.value = [...select.options].some(option => option.value === previous)
        ? previous : '';
      if (!data.loading || data.models[provider].length) select.dataset.initialized = 'true';
    }
    const codex = data.models.codex.length;
    const agy = data.models.agy.length;
    const details = Object.entries(data.errors).map(([provider, reason]) =>
      (provider === 'codex' ? 'Codex' : 'Antigravity') + ' ' + reason);
    modelSummary.textContent = '共 ' + (codex + agy) + ' 个可选项 · Codex ' + codex +
      ' · Antigravity ' + agy + (data.loading ? ' · 正在读取…' : '') +
      (details.length ? ' · ' + details.join('；') : '');
    if (data.loading) {
      setTimeout(loadModels, 1200);
    } else {
      modelsReady = true;
      modelRequestPending = false;
    }
  } catch {
    modelSummary.textContent = '无法读取模型列表，可使用 CLI 默认模型或重试。';
    modelRequestPending = false;
    modelsReady = true;
  }
  renderControls();
}

function renderControls() {
  send.textContent = running ? '发送补充' : '开始协作';
  send.disabled = !connected || sending || stopping || (!running && !modelsReady);
  for (const select of Object.values(modelSelects)) select.disabled = running || sending || !modelsReady;
  document.querySelector('#round-limit').disabled = running || sending;
  document.querySelector('#first-speaker').disabled = running || sending;
  refreshModels.disabled = running || sending || modelRequestPending;
  stop.hidden = !running;
  stop.disabled = !connected || stopping;
  topic.placeholder = running ? '补充要求或提问，AI 将在下一条回复处理' : '输入要讨论的问题';
  status.textContent = !connected ? '连接中断' : stopping ? '正在结束对话…' :
    running ? '协作运行中' : '已连接 · 空闲';
}

function appendEvent(event) {
  const previous = feed.lastElementChild;
  if (event.kind === 'delta' && previous?.dataset.speaker === event.who &&
      previous.dataset.kind === 'delta') {
    previous.querySelector('pre').textContent += event.message;
    return;
  }
  const article = document.createElement('article');
  article.className = event.who + ' ' + event.kind;
  article.dataset.speaker = event.who;
  article.dataset.kind = event.kind;
  const header = document.createElement('header');
  const speaker = document.createElement('strong');
  const time = document.createElement('small');
  const message = document.createElement('pre');
  speaker.textContent = event.who;
  time.textContent = event.time;
  message.textContent = event.message;
  header.append(speaker, time);
  article.append(header, message);
  feed.append(article);
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const response = await fetch('/api/events?after=' + cursor, {cache: 'no-store'});
    if (!response.ok) throw Error();
    const data = await response.json();
    const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight <= 32;
    for (const event of data.events) {
      appendEvent(event);
      cursor = event.id + 1;
    }
    if (atBottom && data.events.length) feed.scrollTop = feed.scrollHeight;
    connected = true;
    running = data.running;
    stopping = data.stopping;
  } catch {
    connected = false;
  } finally {
    refreshing = false;
    renderControls();
  }
}

async function post(path, body) {
  const response = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
  if (!response.ok) throw Error(await response.text());
}

form.onsubmit = async event => {
  event.preventDefault();
  const value = topic.value.trim();
  if (!value || sending || stopping) return;
  sending = true;
  error.textContent = '';
  renderControls();
  try {
    const payload = {topic: value};
    if (!running) {
      const limit = document.querySelector('#round-limit').value;
      payload.max_rounds = limit === '' ? null : Number(limit);
      payload.first = document.querySelector('#first-speaker').value;
      payload.codex = modelSelects.codex.value;
      payload.agy = modelSelects.agy.value;
    }
    await post(running ? '/api/intervene' : '/api/run', payload);
    if (topic.value.trim() === value) topic.value = '';
    running = true;
  } catch (failure) {
    error.textContent = failure.message;
  } finally {
    sending = false;
    renderControls();
    await refresh();
  }
};

stop.onclick = async () => {
  stopping = true;
  error.textContent = '';
  renderControls();
  try {
    await post('/api/stop', {});
  } catch (failure) {
    error.textContent = failure.message;
  } finally {
    await refresh();
  }
};

send.disabled = true;
refreshModels.onclick = () => loadModels(true);
loadModels();
refresh();
setInterval(refresh, 800);
</script></html>'''

class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, content_type):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.end_headers()
        self.wfile.write(body.encode('utf-8'))

    def do_GET(self):
        if self.path == '/':
            return self.reply(200, PAGE, 'text/html; charset=utf-8')
        if self.path in ('/api/models', '/api/models?refresh=1'):
            body = json.dumps(get_models(refresh=self.path.endswith('refresh=1')), ensure_ascii=False)
            return self.reply(200, body, 'application/json; charset=utf-8')
        if self.path.startswith('/api/events'):
            try:
                after = int(self.path.partition('after=')[2] or 0)
            except ValueError:
                after = 0
            with lock:
                body = json.dumps(dict(events=events[max(0, after):], running=running, stopping=stopping), ensure_ascii=False)
            return self.reply(200, body, 'application/json; charset=utf-8')
        self.reply(404, 'Not found', 'text/plain')

    def do_POST(self):
        global running
        if self.path == '/api/stop':
            stop_conversation()
            return self.reply(202, '{}', 'application/json')
        if self.path not in ('/api/run', '/api/intervene'):
            return self.reply(404, 'Not found', 'text/plain')
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 50000:
                raise ValueError()
            payload = json.loads(self.rfile.read(size))
            topic = payload['topic'].strip()
            if not topic or len(topic) > 12000:
                raise ValueError()
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.reply(400, '请输入有效问题', 'text/plain; charset=utf-8')
        if self.path == '/api/run':
            max_rounds = payload.get('max_rounds', 3)
            if max_rounds is not None and (type(max_rounds) is not int or not 1 <= max_rounds <= 100):
                return self.reply(400, '最大轮数须留空或填写 1 至 100 的整数', 'text/plain; charset=utf-8')
            first = payload.get('first', 'codex')
            if first not in ('codex', 'agy'):
                return self.reply(400, '请选择有效的提案方', 'text/plain; charset=utf-8')
            catalog = get_models()
            selected = {}
            for provider in ('codex', 'agy'):
                model = payload.get(provider, catalog['defaults'][provider])
                allowed = {entry['id'] for entry in catalog['models'][provider]}
                if not isinstance(model, str):
                    return self.reply(400, '无效的模型选择', 'text/plain; charset=utf-8')
                if model and model not in allowed and model != catalog['defaults'][provider]:
                    return self.reply(400, '所选模型已不在列表中，请刷新后重选', 'text/plain; charset=utf-8')
                selected[provider] = model
        with lock:
            if self.path == '/api/intervene':
                if not running or stopping:
                    return self.reply(409, '当前没有可介入的对话', 'text/plain; charset=utf-8')
                interventions.append(topic)
                append_event('你', 'message', topic)
                return self.reply(202, '{}', 'application/json')
            if running:
                return self.reply(409, '已有协作正在运行', 'text/plain; charset=utf-8')
            running = True
            interventions.clear()
        threading.Thread(target=collaborate, args=(topic, selected['codex'], selected['agy'], max_rounds, first), daemon=True).start()
        self.reply(202, '{}', 'application/json')

    def log_message(self, *args):
        pass


class LocalServer(ThreadingHTTPServer):
    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def serve(open_browser=False):
    try:
        server = LocalServer(('127.0.0.1', 8765), Handler)
    except OSError as error:
        if error.errno not in (errno.EADDRINUSE, errno.EACCES, 10048, 10013):
            raise
        server = LocalServer(('127.0.0.1', 0), Handler)
        print('Port 8765 is unavailable. Using an available port.', flush=True)

    with server:
        url = f'http://127.0.0.1:{server.server_port}/'
        print(f'AI Collab: {url}', flush=True)
        print('Keep this window open. Press Ctrl+C to stop.', flush=True)
        if open_browser:
            import webbrowser
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    serve()
