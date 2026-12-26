// node preview/build.cjs [output.html] from island/ after npm ci
const fs = require("node:fs"), path = require("node:path");
async function buildPreview(){
const bundle = await require("esbuild").build({
  entryPoints: ["src/main.tsx"], write: false, bundle: true, format:"iife",
  target:"es2022", minify:true, outdir:"out", legalComments:"inline",
  define: {"process.env.NODE_ENV":'"production"'},
  plugins:[{name:"silent", setup(api) {api.onResolve({filter:/lib\/audio$/}, () => ({path:path.join(__dirname,"bridge.js")}));}}],
  alias:Object.fromEntries(["@tauri-apps/api/core","@tauri-apps/api/event"]
    .map(key => [key,path.join(__dirname,"bridge.js")]))
});
const asset = ext => bundle.outputFiles.find(o=>o.path.endsWith(ext)).text;
const html = `<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:">
<title>OnionMint Island · Interactive preview</title>
<style>
${asset(".css")}
html,body{overflow:auto;background:#1c1f21!important}
body{margin:0;color:#f7f7f7;font-family:system-ui,"Segoe UI",sans-serif;background-image:radial-gradient(#ffffff14 1px,transparent 1px)!important;background-size:20px 20px!important}
main{margin:0 auto;max-width:860px;display:flex;flex-direction:column;align-items:center;gap:28px;padding:clamp(20px,9vh,100px) 12px 38px}
#scene{width:100%;display:flex;justify-content:center;min-height:150px;align-items:center}
#root{flex:none;width:610px;height:215px;overflow:hidden;max-width:100%;transition:height .2s ease-out,width .2s ease-out;filter:drop-shadow(0 18px 30px #0003)}
.intro{display:flex;align-items:center;justify-content:space-between;gap:14px;width:min(100%,590px);flex-wrap:wrap}
.intro strong{font-size:13px;font-weight:600;letter-spacing:.1em;text-transform:uppercase;color:#f1f3f2}
.intro span{color:#91dfbe;margin-left:8px;font:12px ui-monospace,monospace}
.intro label{font-size:13px;color:#c5c8ca}
#scenario{margin-left:7px;border-radius:7px;background:#222526;color:#f1f3f2;border:1px solid #494d4d;padding:6px}
aside{max-width:480px;text-align:center;font-size:13px;line-height:1.65;color:#b3b7bb}
aside b{color:white;font-weight:550}
@media(max-width:580px){
 main{padding:30px 6px;gap:22px}.intro{padding:0 14px;justify-content:center}
 #scene[data-expanded=true] #root{min-height:320px} #scene #root:has(.chat-stage){min-height:570px}
 .om-top{padding:9px 10px;gap:3px}.om-brand{margin:0;font-size:0;gap:0}
 .om-tabs button{padding:0 8px;min-width:52px;font-size:12px}
 .om-tabs svg{display:none}.om-tools{gap:0}.om-tools button{width:26px}
 .om-control,.om-result,.om-tracker,.island-pill .chat-stage{padding:5px 10px 11px}
 .om-suggestions,.om-chat-head,.om-task{flex-wrap:wrap}
 .om-suggestions>span{margin-left:0;width:100%;padding-top:7px}
 .om-route{max-width:190px}.om-model{max-width:112px}
 .island-pill .island-input{font-size:13px}.om-control .om-run{padding:0 8px}
 .om-steps>div{max-width:80vw}.om-chat-head .om-loop{width:100%}
 .om-foot,.om-route{font-size:11px}.om-foot{flex-wrap:wrap}.om-task b{min-width:100%}
 .om-control:has(.om-live){gap:3px}.om-control .om-live{font-size:11px}
}
@media(prefers-reduced-motion:reduce){#root{transition:none}}
</style><body><main>
<div class="intro"><div><strong>OnionMint</strong><span>R5 · PREVIEW</span></div>
<label>Simulate<select id="scenario"><option value="auto">Normal run</option><option value="clarify">Vague request</option><option value="blocked">Lost focus</option><option value="review">Unverified result</option><option value="failed">Worker offline</option><option value="interrupt">Voice interruption</option><option value="silence">Silent mic</option><option value="misheard">Misheard phrase</option><option value="room">Switch to public pool</option></select></label></div>
<div id="scene"><div id="root"></div></div>
<aside>Pick <b>Open Calculator</b> and press <b>Run</b>. Change the simulation above to see how Island handles a failure. In <b>Chat</b>, choose the voice interruption simulation, then start <b>Voice conversation</b>.<br><br>In <b>Settings</b>, try a listening test with Normal run, Silent mic or Misheard phrase.<br>Simulated responses only. No Windows actions, microphone access, audio, or network calls.</aside>
</main><script>${asset(".js").replace(/<\/script/gi,"<\\/script")}</script></body></html>`;
fs.writeFileSync(process.argv[2] || "Island-Preview.html",html);
}
buildPreview().catch(e=>{console.error(e); process.exitCode=1;});
