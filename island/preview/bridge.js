// Used exclusively by the preview and the DOM regression tests.
const listeners = new Map();
export async function listen(event, cb) {
  if (!listeners.has(event)) listeners.set(event, new Set());
  listeners.get(event).add(cb);
  return () => listeners.get(event).delete(cb);
}
function emit(name, payload) {
  for (const cb of listeners.get("island:" + name) || []) cb({payload});
}
const check = window.__fixture;
if (check) check.emit = emit;
export const IslandAudio = {};
for (const fn of ["expand","poke","dizzy","drop","permission","collapse","success"]) {
  IslandAudio[fn] = () => { if (check) check.cues.push(fn); };
}
const root = document.getElementById("root");
const stage = document.getElementById("scene");
let mic, calls = 0;
const delay = ms => new Promise(resolve => setTimeout(resolve, check ? ms / 25 : ms));
const trial = document.getElementById("scenario");
trial.addEventListener("change",()=>emit("tray-ready",true));
document.addEventListener("keydown", e => {
  if (e.ctrlKey && e.shiftKey && e.code === "Space") { e.preventDefault(); emit("hotkey-voice"); }
});
export async function invoke(name, args = {}) {
  if (check) check.calls.push([name,args]);
  const scenario = document.getElementById("scenario").value;
  switch (name) {
    case "resize_island":
      root.style.width = args.width + "px";
      root.style.height = args.height + "px";
      stage.dataset.expanded = args.width > 300 ? "true" : "false";
      return;
    case "discover_onionmint_cluster":
      return { proxy_url:"", hook_port:17442, engine_ready:true, hooks_ready:true, connected:true,
        route_generation:scenario==="room"?"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", route_label:scenario==="room"?"Public pool · Preview":"Friend Room · Preview", platform:"windows", loaded_models:["starter-3b"],
        models:[{id:"auto",name:"Auto"}, {id:"starter-3b",name:"Fast"}, {id:"qwen3-vl-4b",name:"Vision"}] };
    case "compare_offline_voice":
    case "listen_offline_voice": {
      if (mic) throw new Error("Test microphone occupied");
      if(check?.micError)throw new Error("Input unavailable");
      return new Promise(resolve => {
        const id=args.captureId;
        const done = t => {
          if (mic?.id !== id) return;
          mic=null;
          if(!t && !check)calls=0;
          if(t)emit("voice-ended",[id,args.pace==="stop"?400:args.pace==="quick"?400:args.pace==="patient"?960:560]);
          if(name==="compare_offline_voice"){
            resolve(!t?null:{audioMs:1500,shortFirst:args.shortFirst,standard:{ms:1300,words:t},
              short:{ms:810,words:check?.missed?"different sample":t}});
          }else resolve(t);
        };
        const chat = !!document.querySelector(".chat-stage");
        const stopOnly = args.pace==="stop";
        const text = stopOnly ? "Stop Island." : chat ? "How do I stop a task?" : "Open Calculator";
        mic={id,done,text};
        const speech = chat ? ++calls : 0;
        (async () => {
          emit("voice-ready",id);
          const blank=scenario==="silence" || check?.silent;
          const followup=chat && speech===2 && scenario==="interrupt";
          const speaking=!blank && (!chat || speech===1 || followup || (speech===2 && check?.second));
          for(let i=0;i<8;i++){
            await delay(220);
            if(mic?.id!==id)return;
            emit("voice-level",[id,speaking?11+((7*i)%19)*3:0]);
            if(i===2 && speaking){
              if(!check?.noOnset)emit("voice-started",id);
              emit("voice-interim",[id,stopOnly?"Stop…":chat?(followup?"Actually…":"How do I…"):"Open…"]);
            }
          }
          if(followup){done("Actually, how do I start a new chat?");return;}
          if(speech===2 && check?.second){done(check.second);return;}
          if(chat && speech>1)await delay(2350);
          done(!speaking ? "" : check?.phrase ?? (scenario==="misheard"?"Open calendar":text));
        })();
      });
    }
    case "stop_offline_voice":
      if (args.discard && !mic)calls=0;
      if (mic?.id===args.captureId) {
        if(args.discard)calls=0;
        mic.done(args.discard?"":mic.text);
      }
      return;
    case "run_local_copilot_goal": {
      const {goal,runId} = args;
      const item = {run_id:runId,project:"Preview",agent:"Tray",total:2,status:"running"};
      await delay(310);
      emit("agent-step", {...item,step:1,title:"Identify the requested app"});
      await delay(650);
      emit("agent-step", {...item,step:2,title:"Check the foreground window"});
      await delay(check?.slowTask ? 6000 : 1550);
      if (scenario === "failed") throw new Error("Simulated worker disconnect. No action was retried.");
      if (scenario === "blocked") return {...item,outcome:"blocked",summary:"The window lost focus. Island stopped before the click."};
      if (scenario === "clarify" || /^(click|open) (it|that)/i.test(goal)) return {...item,outcome:"clarify",summary:"Which app or control do you mean? Add its name and try again."};
      if (scenario === "review" || !/^open (calculator|notepad)$/i.test(goal))
        return {...item,outcome:"review",summary:"The preview has no access to Windows. Choose a sample app to simulate a verified launch."};
      if (check?.mismatch) item.run_id = "old-command";
      return {...item,outcome:"success",summary:goal.slice(5) + " is in the foreground in this simulation."};
    }
    case "stream_chat_completion": {
      if (scenario === "failed") throw new Error("Preview worker disconnected.");
      const question = args.messages[args.messages.length-1].content;
      const words = String(question).includes("Actually") ? ["Choose New chat to clear the current conversation."] : ["This is a preview. ", "To interrupt a task, ", "press Stop or use Ctrl + Shift + Space ", "to dictate a new request."];
      for (const delta of words) {
        await delay(check?.delayText ?? (scenario==="interrupt" ? 2100 : 410));
        emit("chat-delta",{request_id:args.requestId,delta});
        if(check?.partial) {
          emit("chat-delta",{request_id:args.requestId,delta:"Unfinished fragment."});
          throw new Error("Simulated partial reply");
        }
      }
      return words.join("");
    }
    case "inspect_hf_model": throw new Error("Import is disabled in the preview.");
    case "resolve_permission": return true;
    default: return;
  }
}
