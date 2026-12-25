const assert = require("node:assert/strict");
const { execFileSync, spawn } = require("node:child_process");
const http = require("node:http");
const net = require("node:net");
const path = require("node:path");
const { test } = require("node:test");

const projectRoot = path.resolve(__dirname, "..");

async function freePort() {
  const socket = net.createServer();
  await new Promise((resolve) => socket.listen(0, "127.0.0.1", resolve));
  const port = socket.address().port;
  await new Promise((resolve) => socket.close(resolve));
  return port;
}

function runBatch(port) {
  return new Promise((resolve, reject) => {
    const child = spawn("cmd.exe", ["/c", ".\\start.bat"], {
      cwd: projectRoot,
      env: {
        ...process.env,
        STOCKMONITOR_PORT: String(port),
        STOCKMONITOR_SKIP_FETCH: "1",
        STOCKMONITOR_NO_BROWSER: "1",
        STOCKMONITOR_NO_PAUSE: "1",
      },
      stdio: "ignore",
      windowsHide: true,
    });
    const timer = setTimeout(() => { child.kill(); reject(new Error("start.bat timed out")); }, 20000);
    child.once("error", (error) => { clearTimeout(timer); reject(error); });
    child.once("exit", (code) => { clearTimeout(timer); resolve(code); });
  });
}

async function waitForHealth(port) {
  for (let attempt = 0; attempt < 50; attempt++) {
    try {
      const response = await fetch(`http://127.0.0.1:${port}/api/health`, { signal: AbortSignal.timeout(500) });
      if (response.ok) return response.json();
    } catch (_) { /* Waiting for the cold-started server. */ }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error("Cold-started server did not become healthy");
}

function processOnPort(port) {
  const script = `$c=Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort ${port} -State Listen -ErrorAction Stop; $p=Get-CimInstance Win32_Process -Filter ('ProcessId = '+$c.OwningProcess); [pscustomobject]@{pid=$p.ProcessId;commandLine=$p.CommandLine} | ConvertTo-Json -Compress`;
  return JSON.parse(execFileSync("powershell.exe", ["-NoProfile", "-Command", script], { encoding: "utf8" }));
}

test("start.bat cold-starts the local API and rejects an occupied foreign port", { skip: process.platform !== "win32" }, async () => {
  const port = await freePort();
  let launched;
  try {
    assert.equal(await runBatch(port), 0);
    const health = await waitForHealth(port);
    assert.equal(health.status, "ok");
    assert.equal(health.app, "StockMonitor");
    assert.equal(path.resolve(health.project_root).toLowerCase(), projectRoot.toLowerCase());
    launched = processOnPort(port);
    assert.match(launched.commandLine, /scripts\\api_server\.py/i);
  } finally {
    if (launched?.pid) process.kill(launched.pid);
  }

  const occupiedPort = await freePort();
  const foreign = http.createServer((_request, response) => {
    response.writeHead(404);
    response.end();
  });
  await new Promise((resolve) => foreign.listen(occupiedPort, "127.0.0.1", resolve));
  try {
    assert.equal(await runBatch(occupiedPort), 1);
    assert.equal(foreign.listening, true);
  } finally {
    await new Promise((resolve) => foreign.close(resolve));
  }
});
