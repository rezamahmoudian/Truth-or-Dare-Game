// Run with a local Vite server. Fixtures stay isolated from the application API.
const { readdirSync } = require('node:fs');
const { spawnSync } = require('node:child_process');
const { join } = require('node:path');
for (const file of readdirSync(__dirname).filter(file => /^check-.*\.cjs$/.test(file) && file !== 'check-browser.cjs')) {
  console.log(file);
  const result = spawnSync(process.execPath, [join(__dirname, file)], { stdio: 'inherit', timeout: 120000 });
  if (result.status !== 0) {
    console.error('FAILED', file, result.error?.message || result.status);
    process.exitCode = 1;
  } else console.log('OK', file);
}
