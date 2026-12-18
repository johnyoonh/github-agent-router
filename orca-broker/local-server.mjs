// Loopback-only local SQLite broker harness for offline and local acceptance tests.
// Uses the exact handle(request, env) Worker implementation against schema.sql via node:sqlite.
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { handle } from "./worker.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SCHEMA_PATH = path.join(__dirname, "schema.sql");

export function createSqliteD1(dbPath = ":memory:") {
  const db = new DatabaseSync(dbPath);
  const schema = fs.readFileSync(SCHEMA_PATH, "utf8");
  db.exec(schema);
  return {
    db,
    prepare(sql) {
      const stmt = db.prepare(sql);
      return {
        bind(...params) {
          return {
            async run() {
              const info = stmt.run(...params);
              return { success: true, meta: { changes: info.changes } };
            },
            async first() {
              const row = stmt.get(...params);
              return row === undefined ? null : { ...row };
            },
          };
        },
      };
    },
    close() {
      db.close();
    },
  };
}

export function startLocalBroker({
  host = "127.0.0.1",
  port = 0,
  dbPath = ":memory:",
  env = process.env,
} = {}) {
  if (host !== "127.0.0.1" && host !== "localhost") {
    throw new Error("local broker must bind only to loopback (127.0.0.1 or localhost)");
  }
  const d1 = createSqliteD1(dbPath);
  const workerEnv = { ...env, DB: d1 };

  const server = http.createServer(async (req, res) => {
    try {
      const chunks = [];
      let total = 0;
      for await (const chunk of req) {
        total += chunk.length;
        if (total > 16384) {
          res.writeHead(413, { "content-type": "application/json" });
          res.end(JSON.stringify({ error: "payload too large" }));
          return;
        }
        chunks.push(chunk);
      }
      const rawBody = chunks.length ? Buffer.concat(chunks) : undefined;
      const url = `http://${host}:${server.address().port}${req.url || "/"}`;
      const headers = new Headers();
      for (const [k, v] of Object.entries(req.headers)) {
        if (typeof v === "string") headers.set(k, v);
      }
      const request = new Request(url, {
        method: req.method,
        headers,
        body: req.method === "GET" || req.method === "HEAD" ? undefined : rawBody,
      });
      const response = await handle(request, workerEnv);
      res.writeHead(response.status, Object.fromEntries(response.headers.entries()));
      const buf = Buffer.from(await response.arrayBuffer());
      res.end(buf);
    } catch {
      res.writeHead(500, { "content-type": "application/json" });
      res.end(JSON.stringify({ error: "internal error" }));
    }
  });

  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, host, () => {
      const addr = server.address();
      resolve({
        url: `http://${host}:${addr.port}`,
        port: addr.port,
        close: () =>
          new Promise((done) => {
            server.close(() => {
              d1.close();
              done();
            });
          }),
      });
    });
  });
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2);
  let port = 0;
  let dbPath = ":memory:";
  for (let i = 0; i < args.length; i++) {
    if (args[i] === "--port" && args[i + 1]) port = Number(args[++i]);
    else if (args[i] === "--db" && args[i + 1]) dbPath = args[++i];
  }
  const instance = await startLocalBroker({ host: "127.0.0.1", port, dbPath, env: process.env });
  console.log(JSON.stringify({ ok: true, url: instance.url, port: instance.port }));
  const shutdown = async () => {
    await instance.close();
    process.exit(0);
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);
}
