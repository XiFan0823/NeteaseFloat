const { execFile } = require('node:child_process');
const { LoopbackCapture } = require('loopback-capture');
const { RelativeLevels } = require('./audio-levels');
const relativeLevels = new RelativeLevels();

let capture = null, target = null, error = '';
let lastFrame = -Infinity, lastPacket = -Infinity, lastSignal = -Infinity;
let levels = Array(12).fill(0);
const frameSize = 1024;
const hopSize = frameSize / 2;
const sampleRate = 24000;
const pending = new Float64Array(frameSize);
let sampleCount = 0;
const packetTail = new Uint8Array(8);
const tailView = new DataView(packetTail.buffer);
let tailLength = 0;

// A single capture feeds this module synchronously on the Node event loop.
// Fixed windows, FFT coefficients and scratch space are shared between packets.
const windowWeights = new Float64Array(frameSize);
const bitReversed = new Uint16Array(frameSize);
const real = new Float64Array(frameSize);
const imag = new Float64Array(frameSize);
const stages = [];
for (let i = 0, reversed = 0; i < frameSize; i++) {
  windowWeights[i] = .5 - .5 * Math.cos(2 * Math.PI * i / (frameSize - 1));
  bitReversed[i] = reversed;
  let bit = frameSize >> 1;
  while (reversed & bit) {
    reversed ^= bit;
    bit >>= 1;
  }
  reversed ^= bit;
}
for (let length = 2; length <= frameSize; length *= 2) {
  const half = length / 2;
  const cos = new Float64Array(half);
  const sin = new Float64Array(half);
  const angle = -2 * Math.PI / length;
  for (let k = 0; k < half; k++) {
    cos[k] = Math.cos(angle * k);
    sin[k] = Math.sin(angle * k);
  }
  stages.push({length, half, cos, sin});
}

const bands = [60,95,150,230,350,520,780,1150,1700,2500,3800,6000,9000];
const bins = bands.slice(0, -1).map((hz, i) => {
  const start = Math.max(1, Math.floor(hz * frameSize / sampleRate));
  const end = Math.max(start + 1, Math.ceil(bands[i + 1] * frameSize / sampleRate));
  // Quantization noise energy after applying the Hann window.
  const noise = (end - start) * frameSize * .375 / (12 * 32768 * 32768);
  return {start, end, noise};
});
const powers = Array(bins.length).fill(0);

function processFrame(frame) {
  let sumSquares = 0;
  for (let i = 0; i < frameSize; i++) {
    const sample = frame[i];
    sumSquares += sample * sample;
    real[bitReversed[i]] = sample * windowWeights[i];
  }
  const rms = Math.sqrt(sumSquares / frameSize);
  if (sumSquares === 0) {
    powers.fill(0);
  } else {
    imag.fill(0);
    for (const {length, half, cos, sin} of stages) {
      for (let start = 0; start < frameSize; start += length) {
        for (let k = 0; k < half; k++) {
          const a = start + k, b = a + half;
          const tr = cos[k] * real[b] - sin[k] * imag[b];
          const ti = sin[k] * real[b] + cos[k] * imag[b];
          real[b] = real[a] - tr;
          imag[b] = imag[a] - ti;
          real[a] += tr;
          imag[a] += ti;
        }
      }
    }
    for (let band = 0; band < bins.length; band++) {
      const {start, end, noise} = bins[band];
      let sum = 0;
      for (let i = start; i < end; i++) sum += real[i] * real[i] + imag[i] * imag[i];
      powers[band] = sum > 4 * noise ? Math.sqrt(Math.max(0, sum - noise)) / hopSize : 0;
    }
  }
  // Preserve reference tracking even for silent frames. The UI owns
  // attack/release smoothing and receives one update per 512 samples.
  levels = relativeLevels.process(powers, rms);
  lastFrame = performance.now();
  if (levels.some(value => value > 0)) lastSignal = lastFrame;
}

function addSample(sum) {
  pending[sampleCount++] = sum / 131072;
  if (sampleCount === frameSize) {
    processFrame(pending);
    pending.copyWithin(0, hopSize);
    sampleCount = hopSize;
  }
}

function onData(buffer) {
  if (!buffer.length) return;
  lastPacket = performance.now();
  // 48 kHz stereo s16le -> 24 kHz mono. A packet can end between the
  // two stereo frames used per mono sample; carry its tail into the next.
  let offset = 0;
  if (tailLength) {
    while (tailLength < 8 && offset < buffer.length) packetTail[tailLength++] = buffer[offset++];
    if (tailLength < 8) return;
    addSample(tailView.getInt16(0, true) + tailView.getInt16(2, true) +
              tailView.getInt16(4, true) + tailView.getInt16(6, true));
    tailLength = 0;
  }
  for (; offset + 7 < buffer.length; offset += 8) {
    addSample(buffer.readInt16LE(offset) + buffer.readInt16LE(offset + 2) +
              buffer.readInt16LE(offset + 4) + buffer.readInt16LE(offset + 6));
  }
  while (offset < buffer.length) packetTail[tailLength++] = buffer[offset++];
}

// A root captures both its own audio and that of its renderer processes.
const inventoryCommand =
  '$session = (Get-Process -Id $PID).SessionId; ' +
  `$players = Get-CimInstance Win32_Process -Filter "Name = 'cloudmusic.exe'" -ErrorAction Stop | ` +
  'Where-Object { $_.SessionId -eq $session } | Select-Object ProcessId, ParentProcessId, ' +
  '@{Name="Started";Expression={[string]$_.CreationDate.ToFileTimeUtc()}}; ' +
  'ConvertTo-Json -InputObject @($players) -Compress';

function runInventory(executable, args, timeout) {
  return new Promise(resolve => execFile(executable, args,
    {encoding:'utf8', windowsHide:true, timeout}, (err, stdout) => {
      if (err) { resolve(null); return; }
      try {
        const rows = JSON.parse(stdout);
        resolve(Array.isArray(rows) ? rows : null);
      } catch {
        resolve(null);
      }
    }));
}

let nextScriptHostProbe = -Infinity;
async function listPlayers() {
  const system = (process.env.SystemRoot || 'C:\\Windows') + '\\System32\\';
  if (performance.now() >= nextScriptHostProbe) {
    // Both backends return an identity (PID + UTC creation time), not just a
    // process name. An empty successful inventory is distinct from a failure.
    const rows = await runInventory(system + 'cscript.exe',
      ['//NoLogo', '//B', __dirname + '/audio-processes.wsf', String(process.pid)], 1500);
    if (rows !== null) return rows;
    // Some machines disable Windows Script Host. Avoid starting a helper
    // known to be unavailable on every watchdog or brief pause/resume.
    nextScriptHostProbe = performance.now() + 300000;
  }
  return runInventory(system + 'WindowsPowerShell\\v1.0\\powershell.exe',
    ['-NoProfile', '-NonInteractive', '-Command', inventoryCommand], 3500);
}

function sameProcess(a, b) {
  return a?.ProcessId === b?.ProcessId && a?.Started === b?.Started;
}

function selectRoot(players) {
  const byPid = new Map(players.map(player => [player.ProcessId, player]));
  const roots = players.filter(player => {
    const parent = byPid.get(player.ParentProcessId);
    return !parent || parent.Started > player.Started;
  });
  return roots.find(root => sameProcess(root, target)) ||
    roots.sort((a, b) => a.Started.localeCompare(b.Started) || a.ProcessId - b.ProcessId)[0];
}

function stopCapture() {
  const previous = capture;
  capture = null;
  try { previous?.stop(); } catch {}
  sampleCount = tailLength = 0;
  levels.fill(0);
  lastFrame = lastPacket = lastSignal = -Infinity;
  relativeLevels.reset();
}

function attachTo(player) {
  stopCapture();
  target = player;
  try {
    const next = new LoopbackCapture();
    capture = next;
    lastPacket = performance.now();
    next.start(player.ProcessId, buffer => {
      if (capture === next) onData(buffer);
    });
    error = '';
  } catch (e) {
    stopCapture();
    error = String(e.message || e);
  }
}

// Paused islands stop polling. Release capture and skip process discovery
// after a short grace period so quick pause/resume keeps the same stream.
const idleTimeout = 10000;
let lastRead = -Infinity;
let lastScan = -Infinity;
let scanPending = false;
async function refresh() {
  const now = performance.now();
  if (now - lastRead >= idleTimeout) {
    if (capture) stopCapture();
    target = null;
    lastScan = -Infinity;
    return;
  }
  const quiet = now - lastSignal > 2000;
  const interval = !capture ? 3000 : quiet ? 6000 : 20000;
  if (scanPending || now - lastScan < interval) return;
  scanPending = true;
  lastScan = now;
  try {
    const players = await listPlayers();
    if (performance.now() - lastRead >= idleTimeout) return;
    if (!players) {
      if (!capture) error = '无法查询网易云进程';
      return;
    }
    const root = selectRoot(players);
    if (!root) {
      if (capture) stopCapture();
      target = null;
      error = '没有找到 cloudmusic.exe 进程';
      return;
    }
    if (!sameProcess(root, target) || !capture || performance.now() - lastPacket > 10000) {
      attachTo(root);
    }
  } finally {
    scanPending = false;
  }
}

function state() {
  const now = performance.now();
  const waking = now - lastRead >= idleTimeout;
  lastRead = now;
  if (waking) {
    lastScan = -Infinity;
    void refresh();
  }
  const active = now - lastFrame < 250;
  return {
    available: !!capture,
    // Opening is asynchronous. A reader can subscribe now rather than
    // treating initial process discovery as an unavailable device.
    pending: !capture && scanPending,
    source: 'cloudmusic.exe',
    pid: target?.ProcessId ?? null,
    levels: active ? levels.map(x => Math.round(x * 10000) / 10000) : Array(12).fill(0),
    observedAt: Date.now(),
    error: error || undefined,
  };
}

module.exports = {state};
setInterval(refresh, 1000).unref();
