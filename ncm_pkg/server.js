const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { spawn, execFileSync } = require('node:child_process');
const audio = require('./audio');

const config = JSON.parse(fs.readFileSync(path.join(__dirname, 'config.json'), 'utf8'));
const PORT = Number(process.env.NCM_CONTROL_PORT || 17866);
const CDP = 9223;
const PLAYER = process.env.NCM_EXE || config.exePath;
const HTML = fs.readFileSync(path.join(__dirname, 'index.html'));
const AUDIO_HTML = fs.readFileSync(path.join(__dirname, 'audio-bar.html'));
// Keep each result attached to its own track, including overlapping requests.
const lyricCache = new Map();
const lyricJobs = new Map();

async function target() {
  const response = await fetch(`http://127.0.0.1:${CDP}/json`, { signal: AbortSignal.timeout(1500) });
  const pages = await response.json();
  const page = pages.find(x => x.type === 'page' && x.url?.startsWith('orpheus://'));
  if (!page) throw Error('未找到网易云控制页面');
  return page;
}

async function cdp(method, params) {
  const page = await target();
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(page.webSocketDebuggerUrl);
    let settled = false;
    const finish = (error, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      ws.onopen = ws.onmessage = ws.onclose = null;
      // A close during connection establishment may emit a later error.
      ws.onerror = () => {};
      try { ws.close(); } catch { /* Already closed. */ }
      error ? reject(error) : resolve(value);
    };
    const timer = setTimeout(() => finish(Error('网易云响应超时')), 5000);
    ws.onopen = () => {
      try { ws.send(JSON.stringify({ id: 1, method, params })); }
      catch (error) { finish(error); }
    };
    ws.onmessage = event => {
      try {
        const message = JSON.parse(event.data);
        if (message.id !== 1) return;
        const exception = message.result?.exceptionDetails;
        const error = exception?.exception?.description || exception?.text || message.error?.message;
        finish(error ? Error(error) : null,
          method === 'Runtime.evaluate' ? message.result?.result?.value : message.result);
      } catch (error) { finish(error); }
    };
    ws.onerror = () => finish(Error('无法连接网易云控制接口'));
    ws.onclose = () => finish(Error('网易云控制连接已断开'));
  });
}
const evaluate = expression => cdp('Runtime.evaluate', { expression, returnByValue:true, awaitPromise:true });

async function playerState() {
  return evaluate(`(() => {
    if (!window.__ncm_require) webpackJsonp.push([[987661],{987661:function(m,e,r){window.__ncm_require=r}},[[987661]]]);
    const helper=window.__ncm_helper||Object.keys(__ncm_require.m).map(id=>{try { const f=__ncm_require.m[id]; if(!f.toString().includes('getDispatch()')) return null; return Object.values(__ncm_require(id)).find(v=>v&&typeof v.getStore==='function'&&typeof v.getDispatch==='function'); } catch { return null }}).find(Boolean);
    if(!helper) throw Error('未找到客户端状态接口');
    window.__ncm_helper=helper;
    const s=helper.getStore(), p=s.playing||{}, t=p.curPlaying?.track||{};
    const slider=[...document.querySelectorAll('input[type=range]')].find(x=>Math.abs(Number(x.max)-Number(p.resourceDuration))<2);
    const rawSeconds = slider?.value;
    const seconds = typeof rawSeconds === 'number' || (typeof rawSeconds === 'string' && rawSeconds.trim() !== '') ? Number(rawSeconds) : NaN;
    const positionKnown = Number.isFinite(seconds) && seconds >= 0;
    return {id:Number(p.resourceTrackId||p.curPlaying?.resourceId)||null,title:p.resourceName||t.name||'',artist:(p.resourceArtists||t.ar||t.artists||[]).map(x=>x.name).join(' / '),cover:p.resourceCoverUrl||t.al?.picUrl||t.album?.picUrl||'',durationMs:p.resourceDuration?Math.round(p.resourceDuration*1000):(t.dt||t.duration||0),positionMs:positionKnown?Math.round(seconds*1000):0,positionKnown,playing:p.playingState===2};
  })()`);
}

async function getLyrics(id) {
  id = Number(id);
  if (!Number.isSafeInteger(id) || id <= 0) return [];
  const cached = lyricCache.get(id);
  if (cached && Date.now() < cached.expiresAt) return cached.lines;
  if (lyricJobs.has(id)) return lyricJobs.get(id);
  const job = (async () => {
    let lines = cached?.lines || [], ttl = 3000;
    try {
    const data = await evaluate(String.raw`(async()=>{const req=window.__ncm_require,path='/api/song/lyric/v1';const moduleId=Object.keys(req.m).find(k=>req.m[k].toString().includes(path));if(!moduleId)throw Error('歌词接口不可用');const source=req.m[moduleId].toString(),esc=path.replace(/[.*+?^$\x7b\x7d()|[\]\\]/g,'\\$&');const m=source.match(new RegExp('Object\\((\\w+)\\.(\\w+)\\)\\((?:\\{[^{}]*url:)?\\s*"'+esc+'"'));if(!m)throw Error('歌词接口定位失败');const decl=source.match(new RegExp('[,;]\\s*'+m[1]+'\\s*=\\s*n\\((\\d+)\\)'));if(!decl)throw Error('歌词模块定位失败');const fn=req(+decl[1])?.[m[2]];if(typeof fn!=='function')throw Error('歌词接口不可调用');return await fn(path)({id:${Number(id)},lv:-1,tv:-1,cp:false})})()`);
    const parse = value => [...(value||'').matchAll(/\[(\d+):(\d+(?:\.\d+)?)\]([^\n\r]*)/g)].map(x => ({ ms: Math.round((+x[1]*60 + +x[2])*1000), text: x[3].trim() }));
    const main = parse(data.lrc?.lyric), translated = new Map(parse(data.tlyric?.lyric).map(x => [x.ms,x.text]));
      lines = main.map(x => ({ ...x, translation: translated.get(x.ms)||'' }));
      ttl = lines.length ? 600000 : 30000;
    } catch { /* Retry transient failures; do not cache an empty result forever. */ }
    lyricCache.delete(id);
    lyricCache.set(id, { lines, expiresAt: Date.now() + ttl });
    while (lyricCache.size > 12) lyricCache.delete(lyricCache.keys().next().value);
    return lines;
  })();
  lyricJobs.set(id, job);
  try { return await job; }
  finally { if (lyricJobs.get(id) === job) lyricJobs.delete(id); }
}

function send(res, status, data) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', 'Access-Control-Allow-Origin': 'http://127.0.0.1:'+PORT });
  res.end(JSON.stringify(data));
}

http.createServer(async (req,res) => {
  try {
    const url = new URL(req.url, `http://127.0.0.1:${PORT}`);
    if (req.method === 'GET' && url.pathname === '/') { res.writeHead(200, { 'Content-Type':'text/html; charset=utf-8' }); res.end(HTML); return; }
    if (req.method === 'GET' && url.pathname === '/audio-bar') { res.writeHead(200, { 'Content-Type':'text/html; charset=utf-8' }); res.end(AUDIO_HTML); return; }
    if (req.method === 'GET' && url.pathname === '/api/audio') { send(res,200,audio.state()); return; }
    if (req.method === 'GET' && url.pathname === '/api/health') {
      try { await target(); send(res,200,{ready:true,version:'1.0',client:'NetEase Cloud Music'}); }
      catch (error) { send(res,503,{ready:false,error:error.message}); }
      return;
    }
    if (req.method === 'GET' && url.pathname === '/api/state') {
      const state = await playerState();
      state.observedAt = Date.now();
      if (url.searchParams.get('lyrics') !== '0') state.lyrics = await getLyrics(state.id);
      send(res,200,state); return;
    }
    if (req.method === 'POST' && url.pathname === '/api/control') {
      if (req.headers.origin && req.headers.origin !== `http://127.0.0.1:${PORT}`) { send(res,403,{error:'来源不允许'}); return; }
      let body=''; for await (const chunk of req) { body += chunk; if (body.length > 1000) throw Error('请求过长'); }
      const { action, ms } = JSON.parse(body);
      if (!['play','pause','next','previous','seek'].includes(action)) throw Error('未知操作');
      const before = await playerState();
      if (action === 'seek') {
        if (!Number.isFinite(ms) || ms < 0 || ms > before.durationMs) throw Error('无效进度');
        const rect = await evaluate(`(() => { const slider=[...document.querySelectorAll('input[type=range]')].find(x=>Math.abs(Number(x.max)-${before.durationMs/1000})<2); const r=slider?.parentElement?.parentElement?.parentElement?.getBoundingClientRect(); return r?.toJSON() })()`);
        if (!rect?.width) throw Error('进度条不可用');
        const x=rect.left+Math.max(1,Math.min(rect.width-1,ms/before.durationMs*rect.width)), y=rect.top+rect.height/2;
        await cdp('Input.dispatchMouseEvent',{type:'mousePressed',x,y,button:'left',clickCount:1});
        await cdp('Input.dispatchMouseEvent',{type:'mouseReleased',x,y,button:'left',clickCount:1});
      } else {
        const type={play:'playing/resume',pause:'playing/pause',next:'playingList/jump2Track',previous:'playingList/jump2Track'}[action];
        const payload=action==='next'?{flag:1,type:'call'}:action==='previous'?{flag:-1,type:'call'}:{};
        await evaluate(`__ncm_helper.getDispatch()({type:${JSON.stringify(type)},payload:${JSON.stringify(payload)}});true`);
      }
      send(res,200,{ok:true}); return;
    }
    send(res,404,{error:'不存在'});
  } catch (error) { send(res,503,{error:String(error.message||error)}); }
}).listen(PORT,'127.0.0.1',()=>console.log(`控制台: http://127.0.0.1:${PORT}`));

if (process.argv.includes('--launch')) {
  target().catch(() => {
    const running = execFileSync('powershell',['-NoProfile','-NonInteractive','-Command','(Get-Process cloudmusic -ErrorAction SilentlyContinue | Select-Object -First 1).ProcessName'],{encoding:'utf8',windowsHide:true}).trim().toLowerCase()==='cloudmusic';
    if (running) console.error('网易云已在运行。请完全退出网易云（含托盘），然后重新启动本程序。');
    else if (!PLAYER || !fs.existsSync(PLAYER)) console.error('找不到网易云音乐。请修改 config.json 中的 exePath。');
    else spawn(PLAYER,['--remote-debugging-address=127.0.0.1',`--remote-debugging-port=${CDP}`],{cwd:path.dirname(PLAYER),detached:true,stdio:'ignore'}).unref();
  });
}
