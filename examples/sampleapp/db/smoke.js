const { Client } = require('pg');

(async () => {
  const client = new Client({ connectionString: process.env.DATABASE_URL });
  await client.connect();
  await client.query('SELECT count(*) FROM items');
  await client.end();
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
