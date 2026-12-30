// browser.byteswamp.com. Cloudflare Access has already checked who's asking
// before this runs. When the browser is up, requests go straight through to
// it. When it isn't, this shows the start page.
//
// Its AWS key can start and stop the cloud browser and nothing else. The key
// arrives sealed: only this Worker holds SEAL_KEY, which opens it.

const TARGET = 'AmazonEC2ContainerServiceV20141113.';
const OLDEST_HOURS = 5; // backstop: the browser stops itself after 4
const bytes = s => new TextEncoder().encode(s);
const hex = b => [...new Uint8Array(b)].map(x => x.toString(16).padStart(2, '0')).join('');
const sha256 = async s => hex(await crypto.subtle.digest('SHA-256', bytes(s)));
async function hmac(key, s) {
  const k = await crypto.subtle.importKey('raw', typeof key === 'string' ? bytes(key) : key, {name: 'HMAC', hash: 'SHA-256'}, false, ['sign']);
  return crypto.subtle.sign('HMAC', k, bytes(s));
}

let opened;
async function awsSecret(env) {
  if (env.AWS_SECRET_ACCESS_KEY) return env.AWS_SECRET_ACCESS_KEY;
  if (!opened) {
    const key = await crypto.subtle.importKey('jwk', JSON.parse(env.SEAL_KEY), {name: 'RSA-OAEP', hash: 'SHA-256'}, false, ['decrypt']);
    opened = new TextDecoder().decode(await crypto.subtle.decrypt('RSA-OAEP', key, unbase64(env.SEALED_AWS_SECRET)));
  }
  return opened;
}

export async function ecs(env, action, input, now = new Date()) {
  const host = `ecs.${env.AWS_REGION}.amazonaws.com`, body = JSON.stringify(input);
  const stamp = now.toISOString().replace(/[-:]|\.\d{3}/g, ''), day = stamp.slice(0, 8);
  const headers = {'content-type': 'application/x-amz-json-1.1', host, 'x-amz-date': stamp, 'x-amz-target': TARGET + action};
  const names = Object.keys(headers).join(';');
  const canonical = ['POST', '/', '', ...Object.entries(headers).map(([k, v]) => `${k}:${v}`), '', names, await sha256(body)].join('\n');
  const scope = `${day}/${env.AWS_REGION}/ecs/aws4_request`;
  let key = 'AWS4' + await awsSecret(env);
  for (const part of [day, env.AWS_REGION, 'ecs', 'aws4_request']) key = await hmac(key, part);
  const signature = hex(await hmac(key, ['AWS4-HMAC-SHA256', stamp, scope, await sha256(canonical)].join('\n')));
  delete headers.host;
  headers.authorization = `AWS4-HMAC-SHA256 Credential=${env.AWS_ACCESS_KEY_ID}/${scope}, SignedHeaders=${names}, Signature=${signature}`;
  const r = await fetch(`https://${host}/`, {method: 'POST', headers, body});
  if (!r.ok) throw new Error(`${action}: ${r.status} ${(await r.text()).slice(0, 300)}`);
  return r.json();
}

const unbase64 = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));

// Checked here as well as by Cloudflare, so a mistake in the Access settings
// can't leave the start button open to everyone.
export async function isOwner(request, env, now = Date.now()) {
  try {
    const token = request.headers.get('Cf-Access-Jwt-Assertion') || '';
    const [head, claims, signature] = token.split('.');
    const {kid, alg} = JSON.parse(new TextDecoder().decode(unbase64(head)));
    const c = JSON.parse(new TextDecoder().decode(unbase64(claims)));
    if (alg !== 'RS256' || c.iss !== env.ACCESS_TEAM || ![].concat(c.aud).includes(env.ACCESS_AUD)) return false;
    if (!(c.exp * 1000 > now) || c.nbf * 1000 > now + 60000) return false;
    if ((c.email || '').toLowerCase() !== env.OWNER_EMAIL.toLowerCase()) return false;
    const {keys} = await (await fetch(`${env.ACCESS_TEAM}/cdn-cgi/access/certs`, {cf: {cacheTtl: 300}})).json();
    const jwk = keys.find(k => k.kid === kid);
    const key = await crypto.subtle.importKey('jwk', jwk, {name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256'}, false, ['verify']);
    return await crypto.subtle.verify('RSASSA-PKCS1-v1_5', key, unbase64(signature), bytes(`${head}.${claims}`));
  } catch { return false; }
}

async function tasks(env) {
  const {taskArns} = await ecs(env, 'ListTasks', {cluster: env.CLUSTER, desiredStatus: 'RUNNING'});
  if (!taskArns.length) return [];
  return (await ecs(env, 'DescribeTasks', {cluster: env.CLUSTER, tasks: taskArns})).tasks;
}
const profileOf = t => (t.group || '').replace('family:cloud-browser-', '');

async function start(env, profile) {
  const now = await tasks(env);
  const already = now.find(t => profileOf(t) === profile);
  for (const t of now) if (t !== already) await ecs(env, 'StopTask', {cluster: env.CLUSTER, task: t.taskArn, reason: 'switching profile'});
  if (already) return;
  const password = hex(crypto.getRandomValues(new Uint8Array(24)));
  const secret = hex(crypto.getRandomValues(new Uint8Array(24)));
  const r = await ecs(env, 'RunTask', {
    cluster: env.CLUSTER, taskDefinition: `cloud-browser-${profile}`, launchType: 'FARGATE', count: 1,
    networkConfiguration: {awsvpcConfiguration: {subnets: env.SUBNETS.split(','), securityGroups: [env.SECURITY_GROUP], assignPublicIp: 'ENABLED'}},
    overrides: {containerOverrides: [
      {name: 'browser', environment: [{name: 'VNC_PW', value: password}]},
      {name: 'dashboard', environment: [{name: 'VNC_PW', value: password}, {name: 'TOAST_SECRET', value: secret}]},
      {name: 'cloudflared', environment: [{name: 'TUNNEL_TOKEN', value: env.TUNNEL_TOKEN}]}]},
  });
  if (!r.tasks.length) throw new Error('RunTask: ' + JSON.stringify(r.failures));
}

const PROFILES = {work: '💼', personal: '🏠', research: '🔬', social: '📱', banking: '🏦', dev: '🍞'};
const page = `<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Start a browser - Toast Browser</title>
<style>
body{background:#0a0a0f;color:#e8e8f0;font:16px/1.5 system-ui,sans-serif;margin:0;padding:10vh 20px}
main{max-width:560px;margin:auto}h1{font-size:24px;margin:0 0 6px}p{color:#b4b4c8;margin:0 0 20px}
div{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:20px}
button{font:inherit;font-weight:600;color:inherit;background:#12121a;border:1px solid #6b6b8a;border-radius:12px;padding:18px 12px;cursor:pointer;text-transform:capitalize}
button:hover:enabled{border-color:#7c6cfc}button:disabled{opacity:.5;cursor:default}:focus-visible{outline:3px solid #22d3a0;outline-offset:2px}
a{color:#a99fff}
</style><main><h1>Start a browser</h1>
<p>It takes about a minute, and costs about 10¢ an hour while it's on. It switches off after 15 minutes with nobody watching. One runs at a time.</p>
<div>${Object.entries(PROFILES).map(([n, i]) => `<button data-profile="${n}">${i} ${n}</button>`).join('')}</div>
<p id="status" role="status"></p><button id="stop" hidden>Turn it off</button></main>
<script>
const status = document.querySelector('#status'), stop = document.querySelector('#stop');
const buttons = [...document.querySelectorAll('button')], wait = s => new Promise(r => setTimeout(r, s * 1000));
const call = (path, options) => fetch('/__start/' + path, {cache: 'no-store', ...options}).then(r => { if (!r.ok) throw Error(); return r.json(); });
const send = body => call('run', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Toast': '1'}, body: JSON.stringify(body)});
async function follow(profile) {
  buttons.forEach(b => b.disabled = b !== stop); stop.hidden = false;
  for (let i = 0; i < 75; i++) {
    const s = await call('status').catch(() => ({}));
    if (s.ready && s.profile === profile) { location.href = '/'; return; }
    status.textContent = 'Starting ' + profile + '... ' + (i ? i * 4 + ' seconds so far' : '');
    await wait(4);
  }
  status.textContent = "It's taking too long. Turn it off and try again.";
}
buttons.forEach(b => b.onclick = async () => {
  try {
    if (b === stop) { await send({stop: true}); status.textContent = 'Turned off.'; stop.hidden = true; buttons.forEach(x => x.disabled = false); setTimeout(() => location.reload(), 1500); return; }
    buttons.forEach(x => x.disabled = true); await send({profile: b.dataset.profile}); await follow(b.dataset.profile);
  } catch { status.textContent = "That didn't work. Refresh the page and try again."; buttons.forEach(x => x.disabled = false); }
});
call('status').then(s => { if (!s.profile) return; if (s.ready) { stop.hidden = false; status.innerHTML = '<b></b> is on. <a href="/">Open it</a>'; status.querySelector('b').textContent = s.profile; } else follow(s.profile); }).catch(() => {});
</script></html>`;

const reply = (body, status = 200, type = 'application/json') => new Response(typeof body === 'string' ? body : JSON.stringify(body), {status, headers: {
  'Content-Type': type, 'Cache-Control': 'no-store', 'X-Frame-Options': 'DENY', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'}});
const startPage = () => reply(page, 200, 'text/html;charset=utf-8');

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.hostname !== env.HOSTNAME) return reply('Not found', 404, 'text/plain');
    if (!await isOwner(request, env)) return reply('Not allowed', 403, 'text/plain');
    if (!url.pathname.startsWith('/__start')) {
      const r = await fetch(request);
      // 502 and up from Cloudflare itself means the tunnel has nothing behind it.
      return r.status >= 502 && request.method === 'GET' && url.pathname === '/' ? startPage() : r;
    }
    try {
      if (url.pathname === '/__start' && request.method === 'GET') return startPage();
      if (url.pathname === '/__start/status' && request.method === 'GET') {
        const [t] = await tasks(env);
        if (!t) return reply({});
        // Ready means the task's own gateway answers, not just that AWS started it.
        const probe = t.lastStatus === 'RUNNING' && await fetch(new Request(`https://${env.HOSTNAME}/login`, {headers: request.headers, redirect: 'manual'})).catch(() => null);
        return reply({profile: profileOf(t), ready: !!probe && probe.status < 500});
      }
      if (url.pathname === '/__start/run' && request.method === 'POST') {
        if (request.headers.get('Origin') !== url.origin || request.headers.get('X-Toast') !== '1') return reply({error: 'wrong site'}, 403);
        const want = await request.json();
        if (want.stop) for (const t of await tasks(env)) await ecs(env, 'StopTask', {cluster: env.CLUSTER, task: t.taskArn, reason: 'turned off by owner'});
        else if (Object.hasOwn(PROFILES, want.profile)) await start(env, want.profile);
        else return reply({error: 'no such profile'}, 400);
        return reply({ok: true});
      }
    } catch (e) { console.error(String(e)); return reply({error: 'AWS refused or timed out'}, 502); }
    return reply('Not found', 404, 'text/plain');
  },

  // Every 30 minutes: stop anything that somehow outlived its own timer.
  async scheduled(_event, env) {
    for (const t of await tasks(env)) if (Date.now() / 1000 - t.createdAt > OLDEST_HOURS * 3600)
      await ecs(env, 'StopTask', {cluster: env.CLUSTER, task: t.taskArn, reason: 'ran too long'});
  },
};
