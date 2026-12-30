import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
const copy = `${tmpdir()}/toast-worker-${process.pid}.mjs`;
writeFileSync(copy, readFileSync(new URL('../fargate/worker.js', import.meta.url)));
const {default: worker, ecs} = await import(copy);

const env = {HOSTNAME: 'browser.example.com', ACCESS_TEAM: 'https://team.example', ACCESS_AUD: 'aud1', OWNER_EMAIL: 'me@example.com',
  AWS_REGION: 'us-east-2', AWS_ACCESS_KEY_ID: 'AKIDEXAMPLE', AWS_SECRET_ACCESS_KEY: 'x', CLUSTER: 'cloud-browser', SUBNETS: 'subnet-1,subnet-2', SECURITY_GROUP: 'sg-1'};
const pair = await crypto.subtle.generateKey({name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256'}, true, ['sign', 'verify']);
const jwk = {...await crypto.subtle.exportKey('jwk', pair.publicKey), kid: 'k1'};
const b64 = x => Buffer.from(x).toString('base64url');
async function token(change = {}, head = {}) {
  const body = [{alg: 'RS256', kid: 'k1', ...head}, {iss: env.ACCESS_TEAM, aud: ['aud1'], email: 'me@example.com', exp: Date.now() / 1000 + 60, nbf: 0, ...change}].map(x => b64(JSON.stringify(x))).join('.');
  return `${body}.${b64(await crypto.subtle.sign('RSASSA-PKCS1-v1_5', pair.privateKey, Buffer.from(body)))}`;
}
let running, calls, origin;
globalThis.fetch = async (input, init) => {
  const url = typeof input === 'string' ? input : input.url;
  if (url.endsWith('/certs')) return Response.json({keys: [jwk]});
  if (url.includes('amazonaws')) {
    const action = init.headers['x-amz-target'].split('.')[1], body = JSON.parse(init.body);
    calls.push([action, body]);
    if (action === 'ListTasks') return Response.json({taskArns: running.map(t => t.taskArn)});
    if (action === 'DescribeTasks') return Response.json({tasks: running});
    return Response.json({tasks: [{}], failures: []});
  }
  return new Response('origin', {status: origin});
};
const ask = async (path, {jwt, ...init} = {}) => {
  return worker.fetch(new Request(`https://browser.example.com${path}`, {...init, headers: {'Cf-Access-Jwt-Assertion': jwt ?? await token(), ...init.headers}}), env);
};
const run = (body, headers = {}) => ask('/__start/run', {method: 'POST', body: JSON.stringify(body), headers: {Origin: 'https://browser.example.com', 'X-Toast': '1', ...headers}});
test.beforeEach(() => { running = []; calls = []; origin = 530; });

test('only the owner gets in', async () => {
  for (const jwt of ['', 'a.b.c', await token({email: 'x@example.com'}), await token({aud: ['other']}), await token({iss: 'https://evil'}), await token({exp: 1}), await token({}, {alg: 'none'}), (await token()).slice(0, -8) + 'AAAAAAAA'])
    for (const path of ['/', '/__start', '/__start/status', '/p/dev/']) assert.equal((await ask(path, {jwt})).status, 403);
  assert.equal(calls.length, 0);
});
test('start page when off, straight through when on', async () => {
  assert.match(await (await ask('/')).text(), /Start a browser/);
  assert.equal((await ask('/api/profiles')).status, 530);
  origin = 200;
  assert.equal(await (await ask('/')).text(), 'origin');
});
test('starts one profile and stops the other', async () => {
  running = [{taskArn: 'old', group: 'family:cloud-browser-work'}];
  assert.equal((await run({profile: 'dev'})).status, 200);
  assert.deepEqual(calls.filter(c => c[0] === 'StopTask').map(c => c[1].task), ['old']);
  const [, body] = calls.find(c => c[0] === 'RunTask');
  assert.equal(body.taskDefinition, 'cloud-browser-dev');
  const [a, b] = body.overrides.containerOverrides;
  assert.equal(a.environment[0].value, b.environment[0].value);
  assert.notEqual(b.environment[1].value, b.environment[0].value);
});
test('pressing start twice starts one', async () => {
  running = [{taskArn: 'a', group: 'family:cloud-browser-dev'}];
  await run({profile: 'dev'});
  assert.ok(!calls.some(c => ['RunTask', 'StopTask'].includes(c[0])));
});
test('refuses other sites and made-up profiles', async () => {
  assert.equal((await run({profile: 'dev'}, {Origin: 'https://evil.example'})).status, 403);
  assert.equal((await run({profile: 'constructor'})).status, 400);
  assert.equal(calls.length, 0);
});
test('ready only once the gateway answers', async () => {
  running = [{taskArn: 'a', group: 'family:cloud-browser-dev', lastStatus: 'RUNNING'}];
  assert.deepEqual(await (await ask('/__start/status')).json(), {profile: 'dev', ready: false});
  origin = 200;
  assert.deepEqual(await (await ask('/__start/status')).json(), {profile: 'dev', ready: true});
});
test('backstop stops only old ones', async () => {
  running = [{taskArn: 'new', createdAt: Date.now() / 1000 - 60}, {taskArn: 'old', createdAt: Date.now() / 1000 - 6 * 3600}];
  await worker.scheduled({}, env);
  assert.deepEqual(calls.filter(c => c[0] === 'StopTask').map(c => c[1].task), ['old']);
});
