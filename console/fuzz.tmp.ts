import { blankForm, composeBody, parseBody, withField, fieldOf, segments } from "./src/app/ticketForm";
import { loadEdit, composeEdit } from "./src/app/ticketEdit";
let seed=7; const rnd=()=>(seed=(seed*1103515245+12345)&0x7fffffff)/0x7fffffff; const pick=<T,>(a:T[])=>a[Math.floor(rnd()*a.length)]!;
const inner=["ls","## In scope","**How:** ex","What: ex","<!-- begin -->","<!-- open","-->","```sh","~~~","","plain `x`","**UI change:** minor","# h"];
const after=["Explain `<!-- begin` in docs.","Run it.","","Close `-->` it.","- item","a ``x ` y`` b","Show ~~~.","Use ```one``` line"];
function val(){ const block=rnd()<.7; const f=pick(["```","~~~","````"]); const n=Math.floor(rnd()*4);
  const t=Array.from({length:1+Math.floor(rnd()*3)},()=>pick(after));
  if(!block){ while(!t[0]) t.shift(); return t.length? t.join("\n"):"x";}
  const body=Array.from({length:n},()=>pick(inner)).filter(l=>!(l.startsWith(f)&&/^[`~]+$/.test(l)) );
  return [f+pick(["","sh",'html title="<!-- a -->"']),...body,f,...t].join("\n"); }
function restore(prose:string){ const o:any={}; const found=segments(prose); for(const [l,f] of [["What","what"],["Why","why"],["How","how"]]as const){const own=found.filter(s=>s.label===l);const last=own.at(-1)!;const text=prose.slice(last.value,last.end);const typed=text.replace(/\r?\n\r?\n$/,"");o[f]=own.length>1||typed===text?text.trimEnd():typed;} return o;}
let bad:Record<string,number>={}; let ex:any[]=[]; const bodies:string[]=[];
for(let i=0;i<8000;i++){ const v={what:val(),why:val(),how:val()} as any; let f=withField(blankForm(),"title","T"); f=withField(f,"summary","S"); for(const k of ["what","why","how"] as const) f=withField(f,k,v[k]); f=withField(f,"inScope",["a","b"]); f=withField(f,"verify",["ls"]);
  const b=composeBody(f); bodies.push(b); const p=parseBody(b);
  const s=p.sections.findIndex(x=>x.name==="What / Why / How"), e=p.sections.map(x=>x.name).lastIndexOf("In scope");
  const got=restore(p.sections.slice(s,e).map((x,i)=>(i?x.heading:"")+x.text).join(""));
  for(const k of ["what","why","how"]) if(got[k]!==v[k]){bad["draft"]=(bad["draft"]??0)+1; if(ex.length<3) ex.push([k,v[k],got[k],b]); break;}
  for(const [form,bb] of [["new",b],["old",b.replace(/^\*\*(What|Why|How):\*\*\n\n(?=```|~~~)/gm,"**$1:** ")],["space",b.replace(/^\*\*(What|Why|How):\*\*[ ]?/gm,"**$1: **")]] as const){ const l=loadEdit(bb,null) as any; const raw=l.others.some((o:any)=>o.name==="What / Why / How"); if(raw){bad["raw "+form]=(bad["raw "+form]??0)+1;continue;}
   for(const k of ["what","why","how"]) if(l[k]!==v[k].trimEnd()){bad["edit "+form]=(bad["edit "+form]??0)+1; if(ex.length<4) ex.push([form,k,v[k],l[k],bb]); break;}
   if(l.inScope!=="a\nb") bad["scope "+form]=(bad["scope "+form]??0)+1; }
}
console.log(bad); for(const x of ex) console.log(x.join("\n----\n"),"\n==========");
await Bun.write("/tmp/bodies.json",JSON.stringify(bodies));
