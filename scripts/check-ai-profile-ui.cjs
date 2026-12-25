// Isolated UI check with fixture profiles; no accounts or real messages created.
const { launch } = require('./browser.cjs');
const assert = require("node:assert/strict");
const path = require("node:path");
const os = require("node:os");

(async () => {
  const browser = await launch();
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    const errors = [];
    page.on("pageerror", error => { errors.push(error.message); console.error(error.message); });
    await page.addInitScript(() => localStorage.setItem("ft.access", "ui-fixture-token"));
    const settings = {fallback_enabled:true,session_min_minutes:10,session_max_minutes:20};
    const assertNoNotices = async () => {
      assert.doesNotMatch(await page.locator("body").innerText(), /هوش[‌ ]*مصنوعی|مدت جلسه تصادفی|\bAI\b/i);
    };
    const me = {id:1,username:"player",display_name:"امیر",avatar:"a1"};
    const persona = {id:2,username:"ai_0123456789abcdef",display_name:"رها",age:24,avatar:"a2",is_ai:true,
      ai_profile:{city:"شیراز",interests:"موسیقی و بازی"}};
    const room = {id:"test-room",type:"ROOM",status:"ACTIVE",owner_id:1,max_players:2,participants:[me,persona]};
    await page.route("**/api/people/2/", route => route.fulfill({json:persona}));
    await page.route("**/api/conversations/test-room/", route => route.fulfill({json:room}));
    await page.route("**/api/conversations/test-room/messages/**", route => route.fulfill({json:[]}));
    await page.route("**/api/conversations/test-room/game/", route => route.fulfill({json:{session:null,turn:null}}));
    await page.setViewportSize({width:320,height:740});
    const modes = [{ key:"quick", title:"بازی سریع", subtitle:"دونفره", size_min:2, size_max:2, is_featured:true, remaining_today:null, queue_state:"EMPTY" },
      {key:"ai-girls", title:"هم‌بازی تازه", is_ai:true, is_featured:true},
      {key:"deep", title:"بازی جسورانه", subtitle:"سوالات شخصی و جسورانه", size_min:2, size_max:2, remaining_today:null, queue_state:"EMPTY"},
      {key:"group", title:"بازی گروهی", subtitle:"گروهی", size_min:3, size_max:5, remaining_today:null, queue_state:"EMPTY"}];
    const submitted = [];
    await page.route("**/api/lobby/", route => route.fulfill({json:{modes,online_count:0,active_people:[],ai_settings:settings}}));
    await page.route("**/api/game-invitations/", route => route.fulfill({json:{incoming:[],outgoing:[],ready:[]}}));
    await page.route("**/api/match/**", route => {
      if (route.request().method() === "POST") {
        const data = route.request().postDataJSON(); submitted.push(data);
        return route.fulfill({json:{id:submitted.length,mode:data.mode,state:"QUEUED",widened:false,waited_seconds:0,queue_size:1,
          ai_fallback_at:settings.fallback_enabled && data.allow_ai_fallback !== false && data.mode === "quick" ? new Date(Date.now()+120000).toISOString() : null}});
      }
      return route.fulfill({json:{state:"IDLE"}});
    });
    await page.route("**/__ai-lobby*", route => route.fulfill({contentType:"text/html",body:`<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="root"></div><script type="module">
      import RefreshRuntime from '/@react-refresh';
      RefreshRuntime.injectIntoGlobalHook(window);window.$RefreshReg$=()=>{};window.$RefreshSig$=()=>(type)=>type;window.__vite_plugin_react_preamble_installed__=true;
      const {default:React}=await import('/node_modules/.vite/deps/react.js');
      const {default:ReactDOM}=await import('/node_modules/.vite/deps/react-dom_client.js');
      const screenSource=await (await fetch('/src/features/play/PlayScreen.tsx')).text();
      const routerPath=screenSource.match(/"([^"]*react-router-dom[^\"]*)"/)[1];
      const {MemoryRouter,Routes,Route}=await import(routerPath);
      const {useSession}=await import('/src/store/session.ts');
      useSession.setState({user:${JSON.stringify(me)},status:'ready'});
      const {useChat}=await import('/src/store/chat.ts');
      useChat.setState({status:'open'});
      const {ChatRoomScreen}=await import('/src/features/chat/ChatRoomScreen.tsx');
      const {PublicProfileScreen}=await import('/src/features/profile/PublicProfileScreen.tsx');
      const {PlayScreen}=await import('/src/features/play/PlayScreen.tsx');
      await import('/src/index.css');
      const el=React.createElement;
      const screen=location.search ? '/c/test-room' : '/';
      ReactDOM.createRoot(document.getElementById('root')).render(el(MemoryRouter,{initialEntries:[screen]},
        el(Routes,null,el(Route,{path:'/',element:el(PlayScreen)}),
          el(Route,{path:'/c/:id',element:el(ChatRoomScreen)}),
          el(Route,{path:'/people/:userId',element:el(PublicProfileScreen)}))));
    </script></body></html>`}));
    await page.goto("http://localhost:5173/__ai-lobby");
    await page.getByRole("button",{name:/بازی سریع/}).waitFor();
    await assertNoNotices();
    assert.equal(await page.getByRole("checkbox").count(),0);
    assert.equal(await page.getByText("هم‌بازی تازه",{exact:true}).count(),0);
    const daring = page.getByRole("button",{name:/بازی جسورانه.*سوالات شخصی و جسورانه/});
    await daring.locator('img[src="/images/modes/daring.webp"]').evaluate(img => img.decode());
    await daring.click();
    await page.getByRole("button",{name:"انصراف",exact:true}).waitFor();
    assert.equal(submitted.at(-1).mode,"deep");
    await page.getByRole("button",{name:"انصراف",exact:true}).click();
    await page.getByRole("button",{name:/بازی سریع/}).click();
    await page.getByRole("button",{name:"انصراف",exact:true}).waitFor();
    assert.deepEqual(submitted.at(-1), {mode:"quick", ai_consent:false, use_credit:false});
    await assertNoNotices();
    await page.screenshot({animations:"disabled",path:path.join(os.tmpdir(),"ft-search-no-notices.png")});
    await page.getByRole("button",{name:"انصراف",exact:true}).click();
    await page.getByRole("button",{name:/بازی گروهی/}).click();
    await page.getByRole("button",{name:"انصراف",exact:true}).waitFor();
    assert.equal(submitted.at(-1).mode, "group");
    await assertNoNotices();
    settings.fallback_enabled=false;
    await page.reload();
    await page.getByRole("button",{name:/بازی سریع/}).waitFor();
    await assertNoNotices();
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth),true);
    await page.goto("http://localhost:5173/__ai-lobby?chat");
    const header = page.locator(".chat-header button").filter({hasText:persona.display_name});
    await header.waitFor();
    await assertNoNotices();
    await header.click();
    await page.locator(".profile-identity").getByText(persona.display_name,{exact:true}).waitFor();
    await page.getByText(persona.ai_profile.city,{exact:true}).waitFor();
    await assertNoNotices();
    assert.deepEqual(errors,[]);
    console.log("PASS lobby, waiting screen, chat and profile omit AI notices");
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1});
