import assert from 'node:assert/strict';
import { test } from 'node:test';

const hosted = 'https://lucasreed.me/chromacut/';
const signIn = '/login?next=%2Fchromacut%2F';

async function openUploadGate(t, url, sessionStatus) {
  const { hostname, pathname, href } = new URL(url);
  const location = { hostname, pathname, href };
  const classes = new Set(['is-anon']);
  const banner = {};
  globalThis.window = { location };
  globalThis.document = {
    body: {
      classList: {
        toggle(name, on) {
          if (on) classes.add(name);
          else classes.delete(name);
        },
      },
    },
    getElementById: () => banner,
  };
  t.after(() => {
    delete globalThis.window;
    delete globalThis.document;
  });
  t.mock.method(globalThis, 'fetch', async (path) => {
    if (sessionStatus === 404) return new Response(null, { status: 404 });
    if (path === '/auth/me') {
      return new Response('<a class="identity-chip">Account</a>', {
        headers: { 'Content-Type': 'text/html' },
      });
    }
    assert.equal(path, '/auth/verify');
    return Response.json({ authenticated: sessionStatus === 200 }, { status: sessionStatus });
  });

  const gate = await import(`../src/chromacut/static/js/auth.js?session=${sessionStatus}`);
  await gate.ensureResolved();
  const canChooseImage = gate.requireAuth();
  return { canChooseImage, showSignIn: classes.has('is-anon'), destination: location.href, signIn: banner.href };
}

test('a signed-in visitor can choose an image', async (t) => {
  const gate = await openUploadGate(t, hosted, 200);
  assert.equal(gate.canChooseImage, true);
  assert.equal(gate.showSignIn, false);
  assert.equal(gate.destination, hosted);
});

test('an anonymous visitor returns to the extractor after sign-in', async (t) => {
  const gate = await openUploadGate(t, hosted, 401);
  assert.equal(gate.canChooseImage, false);
  assert.equal(gate.showSignIn, true);
  assert.equal(gate.destination, signIn);
  assert.equal(gate.signIn, signIn);
});

test('standalone loopback works without the platform session endpoint', async (t) => {
  const local = 'http://127.0.0.1:6100/';
  const gate = await openUploadGate(t, local, 404);
  assert.equal(gate.canChooseImage, true);
  assert.equal(gate.showSignIn, false);
  assert.equal(gate.destination, local);
});
