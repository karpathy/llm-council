import test from 'node:test';
import assert from 'node:assert/strict';
import { api } from '../src/api.js';

test('a large Chinese reply split inside UTF-8 characters and JSON lines reaches the chat intact', async (t) => {
  const reply = '预算改为 3000 元，继续讨论银杏方案。'.repeat(40);
  const bytes = new TextEncoder().encode(
    'data: ' + JSON.stringify({ type: 'stage3_complete', data: { response: reply } }) + '\r\n\r\n' +
    'data: {"type":"complete"}\n\n',
  );
  t.mock.method(globalThis, 'fetch', async () => new Response(new ReadableStream({
    start(controller) {
      for (let i = 0; i < bytes.length; i += 7) controller.enqueue(bytes.slice(i, i + 7));
      controller.close();
    },
  })));
  const seen = [];
  await api.sendMessageStream('test', '继续', (type, event) => seen.push([type, event.data]));
  assert.deepEqual(seen, [['stage3_complete', { response: reply }], ['complete', undefined]]);
});
