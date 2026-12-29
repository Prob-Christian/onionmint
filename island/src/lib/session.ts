// Decisions here are local. The caller still has to check the route at dispatch.
type Model = { id:string; supports_vision:boolean };
export function chooseChatModel(selected:string, text:string, image:boolean, models:Model[], loaded:string[]) {
  if (selected !== "auto") return selected;
  const ready = new Set(loaded);
  const catalog = models.filter(m => m.id !== "auto" && !m.id.includes("@room:"));
  if (image) {
    const vision = catalog.filter(m => m.supports_vision || /-vl|ui-tars|vision/i.test(m.id));
    return vision.find(m => ready.has(m.id))?.id || vision[0]?.id || "auto";
  }
  const heavy = text.length > 350 || /\b(debug|implement|refactor|compare|analy[sz]e|research|spreadsheet|evidence)\b/i.test(text);
  const order = heavy ? ["flagship-35b-moe","starter-3b"] : ["starter-3b","flagship-35b-moe"];
  const available = new Set(catalog.map(m=>m.id));
  if (heavy && available.has(order[0])) return order[0];
  return order.find(id=>available.has(id)&&ready.has(id)) ||
    catalog.find(m => ready.has(m.id) && !m.supports_vision)?.id ||
    order.find(id=>available.has(id)) || catalog.find(m=>!m.supports_vision)?.id || "auto";
}
const normalizePhrase=(text:string)=>text.toLowerCase().replace(/[,!?.]/g," ").trim().replace(/\s+/g," ");
export function isSpokenStop(text:string) {
  return /^(?:please )?(?:stop island|island stop|cancel island|island cancel)(?: please)?$/.test(normalizePhrase(text));
}
// Plain stop words are reserved only in opt-in hands-free Chat.
export function endChatPhrase(text:string) {
  return isSpokenStop(text) || /^(?:please )?(?:stop|cancel|end (?:the )?conversation|stop listening)(?: please)?$/.test(normalizePhrase(text));
}
const SINGLE_WORD_COMMANDS = new Set([
  "pause", "resume", "undo", "redo", "copy", "paste", "save", "refresh",
  "reload", "back", "forward", "mute", "unmute", "retry", "play", "scroll",
]);
const ACTION_CUE_RE = /\b(open|launch|start|go|visit|play|click|press|tap|type|write|search|find|look|scroll|close|quit|exit|switch|set|turn|change|adjust|volume|mute|unmute|draw|paint|show|point|highlight|run|make|create|delete|remove|copy|paste|undo|save|actually|instead|wait|pause|resume|retry|continue|skip|next|chrome|firefox|edge|spotify|youtube|calculator|notepad|discord|capcut|minecraft|coolmath|gmail|settings|explorer)\b/i;

// Filters Whisper background-noise hallucinations ("chains.", "okay.", "yeah.") before hands-free auto-execution.
export function isLikelyVoiceCommand(text:string, midTask = false) {
  const norm = normalizePhrase(text);
  if (!norm || norm.length < 3) return false;
  const words = norm.split(" ").filter(Boolean);
  if (words.length === 1) {
    return !midTask && SINGLE_WORD_COMMANDS.has(words[0]);
  }
  if (midTask) {
    return norm.length >= 8 && ACTION_CUE_RE.test(norm);
  }
  return norm.length >= 5;
}
export function msLabel(n?:number) {
  if (n === undefined) return "—";
  return n >= 1000 ? (n/1000).toFixed(1)+" s" : Math.round(n)+" ms";
}

export type Pace = "quick" | "balanced" | "patient";
export type Practice = "phrase" | "stop";
export type PracticeResult = "matched" | "different" | "silent" | "cancelled" | "error";
export const practicePhrases = { phrase: "Open Calculator", stop: "Stop Island" } as const;
export function checkPhrase(kind:Practice, transcript:string):PracticeResult {
  if (!transcript.trim()) return "silent";
  const matches = kind === "stop" ? isSpokenStop(transcript) :
    /^open calculator$/.test(transcript.toLowerCase().replace(/[,.!?]/g,"").trim().replace(/\s+/g," "));
  return matches ? "matched" : "different";
}
export type Timings = Record<string,number[]>;
export function summarize(history:Timings){
  const out:Record<string,{count:number,p50:number,p95:number}> = {};
  for(const [key,values] of Object.entries(history)){
    if (!values.length) continue;
    const ordered = values.slice().sort((a,b)=>a-b);
    const percentile = (p:number) => ordered[Math.ceil(ordered.length*p)-1];
    out[key]={count:ordered.length,p50:percentile(.5),p95:percentile(.95)};
  }
  return out;
}
type Decode = {ms:number; words:string|null};
export type Trial = {audioMs:number; shortFirst:boolean; standard:Decode; short:Decode};
export type Score = {ms:number; result:PracticeResult};
export type Comparison = {kind:Practice; audioMs:number; shortFirst:boolean; standard:Score; short:Score};
export function scoreTrial(kind:Practice,trial:Trial):Comparison {
  const score=(pass:Decode):Score=>({
    ms:pass.ms, result:pass.words===null ? "error":checkPhrase(kind,pass.words)
  });
  return {kind, audioMs:trial.audioMs,shortFirst:trial.shortFirst,
    standard:score(trial.standard),short:score(trial.short)};
}
// Count every completed pair, including recognition errors and mismatches.
// Timing summaries still compare only recordings both settings recognized.
export function recognitionCounts(comparisons:Comparison[]) {
  function forKind(kind:Practice) {
    const rows=comparisons.filter(row=>row.kind===kind);
    return {
      attempts:rows.length,
      standardMatched:rows.filter(row=>row.standard.result==="matched").length,
      shortMatched:rows.filter(row=>row.short.result==="matched").length,
      bothMatched:rows.filter(row=>row.standard.result==="matched" && row.short.result==="matched").length,
      shortFirst:rows.filter(row=>row.shortFirst).length
    };
  }
  return {phrase:forKind("phrase"),stop:forKind("stop")};
}
export function reportText(route:{connected:boolean;hooks_ready?:boolean;engine_ready?:boolean;platform:string},
  summary:Record<string,number>,outcome:string,history:Timings,pace:Pace,
  checks:Partial<Record<Practice,PracticeResult>>, interruptions:number, diagnostic:boolean, detected:boolean|undefined,shortClips:boolean,comparisons:Comparison[]) {
  return JSON.stringify({component:"OnionMint Island",build:"R5",protocol:2,platform:route.platform,
    ...(diagnostic?{mode:"listening-check"}:{catalog:route.connected,bridge:!!route.hooks_ready,tray:!!route.engine_ready}),
    stopTestOnset:detected,...(diagnostic?{comparisons,pairedCounts:recognitionCounts(comparisons)}:{shortClips}),
    lastOutcome:outcome, durationsMs:summary, recentMs:summarize(history), pace, checks, interruptions},null,2);
}
