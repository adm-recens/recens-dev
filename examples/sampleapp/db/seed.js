const { Client } = require('pg');

(async () => {
  const client = new Client({ connectionString: process.env.DATABASE_URL });
  await client.connect();
  await client.query(
    "INSERT INTO items (name) SELECT 'seed' WHERE NOT EXISTS (SELECT 1 FROM items)"
  );
  await client.end();
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
