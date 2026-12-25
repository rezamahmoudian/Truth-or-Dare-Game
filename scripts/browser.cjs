const { chromium } = require('../frontend/node_modules/playwright');
const launch = () => chromium.launch({
  channel: process.env.BROWSER_CHANNEL || undefined,
  headless: true,
});
module.exports = { launch };
