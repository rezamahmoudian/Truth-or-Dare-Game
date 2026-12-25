// Run the actual stores against deterministic HTTP and WebSocket fixtures.
const assert = require('node:assert/strict');
const { launch } = require('./browser.cjs');

(async () => {
  const browser = await launch();
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(10000);
    const frames = [];
    const cursors = [];
    let server, refreshes = 0, opens = 0;
    const message = id => ({
      id, conversation_id: 'room', client_id: 'test-' + id, body: String(id),
      created_at: new Date(id * 1000).toISOString(), reactions: {}, meta: {},
    });
    const push = (type, data = {}) => server.send(JSON.stringify({ type, data }));
    await page.routeWebSocket('**/ws/', socket => {
      server = socket;
      opens++;
      socket.onMessage(text => frames.push(JSON.parse(text)));
      if (opens === 1) socket.close({ code: 4401 });
      else push('ready', { user_id: 1 });
    });
    await page.route('**/api/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname === '/api/auth/refresh/') {
        refreshes++;
        return route.fulfill({ json: { access: 'fresh', refresh: 'rotated' } });
      }
      if (!url.pathname.endsWith('/messages/')) return route.fulfill({ json: [] });
      if (!url.searchParams.has('after')) return route.fulfill({ json: [message(1)] });
      const after = Number(url.searchParams.get('after'));
      cursors.push(after);
      if (after === 1) {
        push('chat.message', message(157));
        push('chat.message', { ...message(42), is_deleted: true, body: '' });
        await page.waitForFunction(() => window.chat.getState().messages.room?.some(m => m.id === 157));
      }
      const count = Math.min(100, 157 - after);
      return route.fulfill({ json: Array.from({length: count}, (_, i) => message(after + i + 1)) });
    });
    await page.route('**/__realtime', route => route.fulfill({ contentType: 'text/html', body: `
      <script type="module">
        localStorage.setItem('ft.access', 'expired');
        localStorage.setItem('ft.refresh', 'old');
        const { useChat } = await import('/src/store/chat.ts');
        window.chat = useChat;
        useChat.getState().init();
      </script>` }));
    await page.goto('http://localhost:5173/__realtime');
    await page.waitForFunction(() => window.chat?.getState().status === 'open');
    assert.equal(refreshes, 1);
    assert.equal(await page.evaluate(() => localStorage.getItem('ft.refresh')), 'rotated');
    console.log('PASS rejected socket refreshes once and reopens');
    await page.evaluate(() => window.chat.getState().openConversation('room'));
    await server.close({ code: 1012 });
    await page.waitForFunction(() => window.chat.getState().messages.room.length === 157);
    const history = await page.evaluate(() => window.chat.getState().messages.room);
    assert.deepEqual(cursors, [1, 101]);
    assert.deepEqual(history.map(m => m.id), Array.from({ length: 157 }, (_, i) => i + 1));
    assert.equal(history[41].is_deleted, true);
    await page.evaluate(() => window.chat.getState().closeConversation());
    push('chat.message', message(158));
    await page.waitForTimeout(100);
    assert.equal(await page.evaluate(() => window.chat.getState().messages.room), undefined);
    assert.ok(frames.some(f => f.type === 'chat.read' && f.data.up_to_message_id === 157));
    console.log('PASS reconnect merges live and paged messages, preserves deletion and releases history');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
