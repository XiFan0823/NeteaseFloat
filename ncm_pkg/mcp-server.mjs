import readline from 'node:readline';

const base = 'http://127.0.0.1:'+(process.env.NCM_CONTROL_PORT||'17866');
const tools = [
  { name:'netease_get_state', description:'读取网易云当前歌曲、歌手、封面、播放状态、毫秒进度和逐行歌词。', inputSchema:{type:'object',properties:{includeLyrics:{type:'boolean',description:'是否包含歌词，默认 true'}},additionalProperties:false} },
  { name:'netease_get_audio_levels', description:'读取仅由网易云进程树输出的 12 个频段强度，范围 0 到 1。', inputSchema:{type:'object',properties:{},additionalProperties:false} },
  { name:'netease_control', description:'控制网易云播放、暂停、上一首、下一首或跳转到指定毫秒。操作后请重新读取状态确认。', inputSchema:{type:'object',properties:{action:{type:'string',enum:['play','pause','next','previous','seek']},ms:{type:'number',minimum:0,description:'仅 seek 操作需要，单位毫秒'}},required:['action'],additionalProperties:false} },
];

async function api(url, options) {
  const response = await fetch(base+url,{signal:AbortSignal.timeout(8000),...options});
  const value = await response.json();
  if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
  return value;
}

const write = value => process.stdout.write(JSON.stringify(value)+'\n');
async function handle(message) {
  if (message.id === undefined) return;
  const reply = {jsonrpc:'2.0',id:message.id};
  try {
    switch (message.method) {
      case 'initialize':
        reply.result={protocolVersion:['2025-11-25','2025-06-18','2025-03-26'].includes(message.params?.protocolVersion)?message.params.protocolVersion:'2025-11-25',capabilities:{tools:{}},serverInfo:{name:'netease-local-control',version:'1.0.0'}};
        break;
      case 'ping': reply.result={}; break;
      case 'tools/list': reply.result={tools}; break;
      case 'tools/call': {
        const {name,arguments:args={}}=message.params||{};
        let data;
        if (name==='netease_get_state') {
          if (args.includeLyrics!==undefined&&typeof args.includeLyrics!=='boolean') throw Error('includeLyrics 必须为布尔值');
          data=await api('/api/state'+(args.includeLyrics===false?'?lyrics=0':''));
        } else if (name==='netease_get_audio_levels') {
          data=await api('/api/audio');
        } else if (name==='netease_control') {
          if (!['play','pause','next','previous','seek'].includes(args.action)) throw Error('无效 action');
          if (args.action==='seek'&&(!Number.isFinite(args.ms)||args.ms<0)) throw Error('seek 需要非负的 ms');
          data=await api('/api/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:args.action,ms:args.ms})});
        } else { reply.error={code:-32602,message:'未知工具'}; break; }
        reply.result={content:[{type:'text',text:JSON.stringify(data)}]};
        break;
      }
      default: reply.error={code:-32601,message:'未知方法'};
    }
  } catch (error) {
    if (message.method==='tools/call') reply.result={content:[{type:'text',text:String(error.message||error)}],isError:true};
    else reply.error={code:-32603,message:String(error.message||error)};
  }
  write(reply);
}

const input=readline.createInterface({input:process.stdin,crlfDelay:Infinity});
input.on('line',line=>{try{handle(JSON.parse(line))}catch{write({jsonrpc:'2.0',id:null,error:{code:-32700,message:'JSON 解析失败'}})}});
