// Test the real chat route against an isolated game. No accounts or messages are sent.
const assert = require("node:assert/strict");
const { join } = require("node:path");
const { tmpdir } = require("node:os");
const { launch } = require("./browser.cjs");

(async () => {
  const browser = await launch();
  try {
    const page = await browser.newPage({ reducedMotion: "reduce" });
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    page.setDefaultTimeout(6000);
    await page.addInitScript(() => localStorage.setItem("ft.access", "stage-fixture"));
    let socket;
    await page.routeWebSocket("**/ws/", ws => {
      socket = ws;
      ws.send(JSON.stringify({ type: "ready" }));
    });
    const me = { id: 1, username: "one", display_name: "امین", avatar: "a3", is_onboarded: true };
    const other = { id: 2, username: "two", display_name: "مهسا", avatar: "a2", avatar_url: "/images/modes/girl.jpg" };
    const room = { id: "stage-room", type: "DIRECT", status: "ACTIVE", max_players: 2, participants: [me,other] };
    const stages = { titles: ["یخ‌شکنی","صمیمی","خصوصی","جسورانه","بی‌سانسور","جنجالی","XXX"],
      current: 1, unlocked: 1, score: 2, goal: 4, queued: null, consents: [] };
    const session = { id: 32, conversation_id: room.id, status: "ACTIVE", turn_order: [1,2], round_number: 2, stages };
    const turn = { id: 37, player_id: 1, status: "CHOOSING", confirmations: [], confirmations_required: 1 };
    const now = new Date().toISOString();
    const messages = [
      [other, "سلام! آماده‌ای شروع کنیم؟"], [me, "آره، بذار اول من حدس بزنم 😄"],
      [null, "چه چیزی هست که با شنیدنش یهو برمی‌گردی به یه خاطرهٔ خوب؟"],
      [other, "صدای بارون روی سقف خونهٔ مادربزرگم تو شمال 🌧️"], [me, "چه جالب! برای من بوی نون تازه‌ست."],
      [other, "خب حالا نوبت توئه، جرئت یا حقیقت؟"],
    ].map(([sender,body],i) => ({id:i+1,body,sender,conversation_id:room.id,created_at:now,
      type:sender ? "TEXT" : "GAME_PROMPT",meta:sender ? {} : {choice:"TRUTH",stage_title:"یخ‌شکنی"},reactions:{}}));
    const requests = [];
    await page.route("**/api/**", route => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      let json = [];
      if (path.endsWith("/users/me/")) json = me;
      if (path.endsWith("/friends/")) json = {friends:[other],incoming:[],outgoing:[]};
      if (path.endsWith("/game-invitations/")) json = {incoming:[],outgoing:[],ready:[]};
      if (path.endsWith("/conversations/")) json = [room];
      if (path.endsWith("/stage-room/")) json = room;
      if (path.endsWith("/messages/")) json = messages;
      if (path.endsWith("/game/")) {
        if (req.method() === "PATCH") {
          const body = req.postDataJSON();
          requests.push(body);
          if (body.target === 7) stages.consents = [1];
          else if (turn.status === "CHOOSING") stages.current = body.target;
          else stages.queued = body.target;
        }
        json = {session, turn};
      }
      return route.fulfill({json});
    });
    const bar = page.locator(".stage-bar");
    const items = page.locator(".stage-item");
    const shot = name => page.screenshot({path:join(tmpdir(),"ft-stage-"+name+".png")});
    async function show(width,height,n) {
      Object.assign(stages,{current:n,unlocked:n,queued:null,consents:[]});
      await page.setViewportSize({width,height});
      await page.goto("http://127.0.0.1:5173/c/stage-room");
      await page.locator(".stage-bar").waitFor();
      await page.locator(".chat-question-card").waitFor();
      await page.evaluate(()=>document.fonts.ready);
      assert.equal(await page.locator(".app-shell").evaluate(el=>el.scrollWidth<=el.clientWidth),true);
      assert.ok(await page.locator(".chat-composer-bar").evaluate(el=>el.getBoundingClientRect().bottom<=innerHeight+1));
      await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
      await page.waitForFunction(() => {
        const e = document.querySelector(".chat-message-list");
        return e && e.scrollHeight - e.scrollTop - e.clientHeight <= 1;
      });
      await shot(width+"-"+n);
      await bar.click();
      await page.getByRole("dialog").waitFor();
      assert.equal(await items.count(),7);
      assert.equal(await page.locator(".stage-sheet").evaluate(el=>el.scrollWidth<=el.clientWidth),true);
      assert.equal(await page.locator("[data-locked=true]:disabled").count(),7-n);
      await shot(width+"-"+n+"-sheet");
    }
    for(const n of [1,2,3,4,5,6,7]){
      await show(390,844,n);
      await page.keyboard.press("Escape");
    }
    await show(320,568,4);
    await items.nth(1).click();
    await page.getByText("فقط همین مرحله").waitFor();
    assert.deepEqual(requests.shift(),{turn_id:37,target:2});
    await bar.click();
    await items.nth(3).click();
    await page.locator(".stage-4.staged").waitFor();
    turn.status = "ANSWERING";
    await show(360,400,3);
    await items.first().click();
    await bar.getByText("سؤال بعدی · یخ‌شکنی").waitFor();
    await show(768,900,6);
    stages.unlocked = 7;
    await page.reload();
    await bar.click();
    await items.last().click();
    await page.locator(".stage-approve").click();
    await bar.getByText("منتظر موافقت بقیه").waitFor();
    assert.equal(requests.at(-1).target,7);
    stages.consents = [1,2];
    stages.current = 7;
    socket.send(JSON.stringify({type:"game.state",data:{session,turn}}));
    await page.locator(".stage-7.staged").waitFor();
    await bar.getByText("مرحلهٔ آخر").waitFor();
    assert.deepEqual(errors,[]);
    console.log("PASS seven themes, locked steps, switching, deferred selection, consent, small screens and desktop");
  } finally {
    await browser.close();
  }
})().catch(err=>{console.error(err);process.exitCode=1;});
