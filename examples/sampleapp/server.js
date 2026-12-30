const http = require('node:http');
const { Pool } = require('pg');

const port = Number(process.env.PORT || 3000);
const pool = new Pool({ connectionString: process.env.DATABASE_URL });
pool.on('error', () => {});

function sendJson(res, status, body) {
  const payload = JSON.stringify(body);
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'content-length': Buffer.byteLength(payload),
  });
  res.end(payload);
}

const server = http.createServer(async (req, res) => {
  const path = new URL(req.url || '/', 'http://localhost').pathname;
  if (req.method === 'GET' && path === '/') {
    sendJson(res, 200, { service: 'sampleapp', status: 'ok' });
    return;
  }
  if (req.method === 'GET' && path === '/health') {
    try {
      await pool.query('SELECT 1');
      sendJson(res, 200, { status: 'ok', database: 'up' });
    } catch (err) {
      sendJson(res, 503, { status: 'degraded', error: err instanceof Error ? err.message : String(err) });
    }
    return;
  }
  if (req.method === 'GET' && path === '/items') {
    try {
      const result = await pool.query('SELECT id, name FROM items ORDER BY id');
      sendJson(res, 200, { items: result.rows });
    } catch (err) {
      sendJson(res, 503, { error: err instanceof Error ? err.message : String(err) });
    }
    return;
  }
  sendJson(res, 404, { error: 'not found' });
});

server.listen(port, '0.0.0.0', () => {
  console.log(`sampleapp listening on 0.0.0.0:${port}`);
});

function shutdown() {
  server.close(() => {
    pool.end().finally(() => process.exit(0));
  });
}
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
