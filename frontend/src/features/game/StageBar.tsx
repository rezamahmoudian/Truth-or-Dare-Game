import { useEffect, useRef, useState } from "react";
import { ApiError } from "@/lib/auth";
import { faNum } from "@/lib/dates";
import type { StageProgress, Turn } from "@/lib/types";
import { useGame } from "@/store/game";
import "./stages.css";

const descriptions = [
  "یه شروع سبک برای آشنا شدن",
  "خاطره‌ها و حس‌های مشترک",
  "حرف‌هایی که به هر کسی نمی‌گی",
  "کشش، علاقه و اعتراف‌های سخت",
  "رک و بی‌تعارف دربارهٔ رابطه",
  "دوراهی‌ها و بحث‌های داغ",
  "سؤال‌های مستقیم جنسی · ۱۸+",
];

// Outlines are shared by the medals and the quieter wallpaper motifs.
const symbols = [
  "M12 2v20M3.34 7l17.32 10M3.34 17 20.66 7M9 4l3 3 3-3M9 20l3-3 3 3M3.6 10.6l4.1-1.1-1.1-4M17.4 18.5l-1.1-4 4.1-1.1M6.6 18.5l1.1-4-4.1-1.1M20.4 10.6l-4.1-1.1 1.1-4",
  "M12 21S2 15 2 8.5C2 3 8.5 1.5 12 6c3.5-4.5 10-3 10 2.5C22 15 12 21 12 21Z M5.5 9Q5.5 7 7.5 7",
  "M20.5 14A9 9 0 1 1 10 3.5 7.5 7.5 0 0 0 20.5 14Z M17 2v6m-3-3h6",
  "M13 2c2 6-3 6-1 10 2-1 4-2 4-5 8 8 2 15-4 15-5 0-10-4-7-11 0 2 1 3 2 3C6 8 11 7 13 2Z",
  "M3 12C6 6 9 5 12 5s6 1 9 7c-3 6-6 7-9 7s-6-1-9-7Z M15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z",
  "M14 2 4 14h7l-1 8 10-12h-7Z",
  "M2 9l4 6m0-6-4 6m7-8 6 10m0-10L9 17m9-8 4 6m0-6-4 6",
];

function Mark({ stage }: { stage: number }) {
  return <span className="stage-medal" aria-hidden="true">
    <svg viewBox="0 0 24 24"><path d={symbols[stage - 1]} /></svg>
  </span>;
}

function Icon({ name }: { name: "close" | "lock" | "next" | "check" | "down" }) {
  const paths = { close: "M6 6l12 12M6 18 18 6", lock: "M7 10V7a5 5 0 0 1 10 0v3M6 10h12q2 0 2 2v7q0 2-2 2H6q-2 0-2-2v-7q0-2 2-2ZM12 14v3", next: "m15 5-7 7 7 7", check: "m5 12 5 5 9-10", down: "m5 9 7 7 7-7" };
  return <svg className="stage-icon" viewBox="0 0 24 24" aria-hidden="true"><path d={paths[name]} /></svg>;
}

export function StageSky({ stage }: { stage: number }) {
  return <svg className="stage-sky" width="100%" height="100%" aria-hidden="true">
    <defs>
      <pattern id="stage-pattern" width="188" height="174" patternUnits="userSpaceOnUse">
        <g fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round">
          <path transform="translate(22 26) rotate(-18 12 12)" d={symbols[stage - 1]} />
          <path transform="translate(113 109) scale(.78) rotate(22 12 12)" d={symbols[stage - 1]} />
          <path d="M135 29q0 7 6 7-6 0-6 7 0-7-6-7 6 0 6-7ZM38 120q0 5 5 5-5 0-5 5 0-5-5-5 5 0 5-5Z" />
          <circle cx="89" cy="69" r="2" /><circle cx="166" cy="146" r="1.2" />
          <path d="M6 89h4m-2-2v4M75 154h4m-2-2v4" />
        </g>
      </pattern>
    </defs>
    <rect width="100%" height="100%" fill="url(#stage-pattern)" />
  </svg>;
}

type Props = {
  stages: StageProgress;
  turn: Turn;
  selfId: number;
  conversationId: string;
  playing: boolean;
};

export function StageBar({ stages, turn, selfId, conversationId, playing }: Props) {
  const { titles, current, unlocked, score, goal, queued, consents } = stages;
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [adult, setAdult] = useState(false);
  const [error, setError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const selectStage = useGame(s => s.selectStage);
  const final = titles.length;
  const waiting = consents.includes(selfId);
  const atFront = current === unlocked && unlocked < final;
  const status = queued ? `سؤال بعدی · ${titles[queued - 1]}`
    : current === final ? "مرحلهٔ آخر"
    : waiting ? "منتظر موافقت بقیه"
    : consents.length ? "دعوت به XXX"
    : unlocked === final && current === final - 1 ? "XXX باز شد"
    : !atFront ? "فقط همین مرحله"
    : `${faNum(goal - score)} پاسخ تا ${titles[current]}`;
  useEffect(() => {
    const panel = dialog.current;
    if (!open || !panel) return;
    panel.showModal();
    return () => panel.close();
  }, [open]);

  useEffect(() => {
    if (adult) dialog.current?.querySelector<HTMLButtonElement>(".stage-approve")?.focus();
  }, [adult]);

  async function choose(target: number) {
    setBusy(true);
    setError("");
    try {
      await selectStage(conversationId, turn.id, target);
      setOpen(false);
    } catch (err) {
      setError(err instanceof ApiError && err.firstMessage ? err.firstMessage : "تغییر مرحله ممکن نشد. دوباره تلاش کن.");
    } finally {
      setBusy(false);
    }
  }

  return <>
    <button className="stage-bar" type="button" aria-haspopup="dialog" aria-expanded={open}
      onClick={() => { setAdult(false); setError(""); setOpen(true); }}>
      <Mark stage={current} />
      <span className="stage-line" aria-live="polite">
        <span><strong>{faNum(current)}. {titles[current - 1]}</strong><small>{status}</small></span>
        <span className="stage-track" aria-hidden="true">
          {titles.map((title, i) => <i key={title} data-active={i === current - 1}
            data-open={i < unlocked} />)}
        </span>
      </span>
      <span className="stage-trigger">مراحل <Icon name="down" /></span>
    </button>
    {open && <dialog ref={dialog} className="stage-sheet" aria-labelledby="stages-heading"
      onCancel={() => setOpen(false)} onClick={e => { if (e.target === e.currentTarget) setOpen(false); }}>
      <div className="stage-content">
        <header>
          <div><h2 id="stages-heading">مراحل بازی</h2>
            <p>{faNum(unlocked)} مرحله از {faNum(final)} مرحله باز شده</p></div>
          <button type="button" aria-label="بستن مراحل" onClick={() => setOpen(false)}><Icon name="close" /></button>
        </header>
        <ol>
          {titles.map((title, i) => {
            const n = i + 1;
            const locked = n > unlocked;
            const active = n === current;
            const next = n === queued;
            const canCancel = active && current !== final && (queued !== null || consents.length > 0);
            const text = locked ? "قفل" : next ? "بعدی" : canCancel ? "لغو تغییر" : active ? "در حال بازی" : n === unlocked ? "ادامه" : "بازی";
            return <li key={title} className={`stage-${n}`}>
              <button type="button" className="stage-item" aria-current={active ? "step" : undefined}
                data-locked={locked} disabled={!playing || busy || locked || next || (active && !canCancel)}
                onClick={() => n === final && !active ? setAdult(true) : void choose(n)}>
                <Mark stage={n} />
                {n < unlocked && !active && <span className="stage-done"><Icon name="check" /></span>}
                <span className="stage-details"><strong>{faNum(n)}. {title}</strong>
                  <small>{descriptions[i]}</small></span>
                {locked ? <><span className="sr-only">قفل</span><Icon name="lock" /></> :
                  <span className="stage-action">{text}{!active && !next && <Icon name="next" />}</span>}
              </button>
            </li>;
          })}
        </ol>
        <footer>
          {adult && unlocked === final && current !== final
            ? <><p>در XXX سؤال‌های مستقیم جنسی پرسیده می‌شه. ورود با موافقت همهٔ بازیکن‌های بزرگسال ممکنه.</p>
              <button type="button" className="stage-approve" disabled={busy}
                onClick={() => void choose(waiting ? current : final)}>{waiting ? "پس گرفتن موافقت" : "با ورود به XXX موافقم"}</button></>
            : <p>{!playing ? "فقط بازیکن‌های این دست می‌تونن مرحله رو عوض کنن."
              : queued ? `از سؤال بعدی در مرحلهٔ ${titles[queued - 1]} بازی می‌کنید.`
              : atFront ? `با ${faNum(goal - score)} پاسخ تأییدشدهٔ دیگه «${titles[current]}» باز می‌شه.`
              : current === final ? "به مرحلهٔ آخر رسیدید. هر وقت بخواید می‌تونید برگردید."
              : unlocked === final ? "ورود به XXX با موافقت همهٔ بازیکن‌های بزرگسال ممکنه."
              : `برای پیشرفت، به «${titles[unlocked - 1]}» برگردید.`}
              {unlocked > 1 && !queued && <span>انتخاب مرحلهٔ قبلی، بازی رو {turn.status !== "CHOOSING" ? "از سؤال بعدی " : ""}روی همون مرحله نگه می‌داره.</span>}</p>}
          {error && <p role="alert">{error}</p>}
        </footer>
      </div>
    </dialog>}
  </>;
}
