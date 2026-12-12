"""An outage you can play back: one HTML file with a chart recorder in it.

The pen stands still and the paper runs, as on the machines that drew these lines before screens did. Errors and latency are
drawn as they were, deaths are stamped on the paper where they happened, changes are noted in the margin, and at the end the
paper is pulled back to show the whole thing. It plays in half a minute, with sound if wanted, and needs nothing: no server, no
account, no network. Put it in the postmortem, or play it in the meeting.

It shows what was recorded and says so; it never says why. A finished test can be played the same way, with both copies on one
strip.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

POINTS = 600
STRIPS = (("error_rate", "Error rate", "%"), ("p99_latency", "Latency, slowest 1%", " ms"), ("memory_usage", "Memory", "%"))


def _num(v, digits: int = 4):
    return None if v is None or v != v else float(f"{v:.{digits}g}")


def _times(n: int) -> str:
    return {1: "once", 2: "twice"}.get(n, f"{n} times")


def collect(namespace: str, deployment: str, hours: float = 6, until: float | None = None) -> dict:
    """What the film shows of one workload: its strips, and what happened when."""
    from backend.harness.prometheus import k8s_entity_id

    from . import alibi, kit, presence
    from . import guard_context as C
    from .brief_cli import _items

    k, now = kit.kube(quiet=True), time.time()
    end = min(until or now, now)
    span = max(0.25, min(float(hours), 24 * 7)) * 3600
    start = end - span
    events = []
    for r in C._rows(presence._blackbox(), "SELECT COALESCE(finished, recorded) AS at, reason, exit_code, container, logs FROM deaths "
                                           "WHERE namespace=? AND workload=? AND COALESCE(finished, recorded) BETWEEN ? AND ? "
                                           "ORDER BY at", (namespace, deployment, start, end)):
        events.append({"at": r["at"], "kind": "death", "what": r["reason"] or "Died", "more": _last_line(r.get("logs"))})
    try:
        for r in alibi.rollouts(_items(k.apps.list_namespaced_replica_set(namespace)), start):
            if r["deployment"] == deployment and r["at"] <= end:
                events.append({"at": r["at"], "kind": "change", "what": "Rollout", "more": "; ".join(r["words"])})
    except Exception:  # noqa: BLE001 - the film is still worth it without the rollouts
        pass
    for c in C.known(presence.recorded_changes, start, end):
        if c["where"].endswith("/" + deployment):
            events.append({"at": c["at"], "kind": "change", "what": "Sniffdog", "more": C._short(c["words"], 160)})
    strips, traffic, rise = [], [], None
    metrics = kit.metrics(k)
    if metrics is not None:
        step = max(15.0, span / POINTS)
        last = end - end % step
        first = last - span
        source, entity = metrics.endpoint.source(), k8s_entity_id(namespace, deployment)
        for name, title, unit in STRIPS:
            values = alibi._series(metrics, source, entity, name, first, last, step)
            if sum(v is not None for v in values) < 4:
                continue
            strips.append({"name": title, "unit": unit, "from": first, "step": step,
                           "lines": [{"name": "", "role": "pen", "values": [_num(v) for v in values]}], "metric": name})
            if rise is None and name != "memory_usage":
                rise = alibi.onset([first + i * step for i in range(len(values))], values, alibi.FLOOR.get(name, 0.0), step)
                rise = rise and (title, unit, rise)
        traffic = [_num(v) for v in alibi._series(metrics, source, entity, "requests_per_second", first, last, step)]
    if not strips and not events:
        raise ValueError(f"nothing was recorded about {namespace}/{deployment} in that time, so there is nothing to play")
    died = [e for e in events if e["kind"] == "death"]
    if died:
        title = f"{deployment} went down {_times(len(died))}"
    elif rise:
        title = f"{rise[0].split(',')[0]} on {deployment} went from {rise[2].before:.3g}{rise[1]} to {rise[2].after:.3g}{rise[1]}"
    else:
        title = f"{deployment}, {hours:g} hours"
    if rise:
        events.append({"at": rise[2].surely, "kind": "note", "what": "It was bad by here", "more": f"{rise[0].lower()} had left its normal "
                       f"{rise[2].before:.3g}{rise[1]}"})
    return _finish({"title": title, "where": f"{deployment} in {namespace}", "start": start, "end": end, "strips": strips,
                    "traffic": traffic, "events": events, "closing": ""})


def of_test(race: dict) -> dict:
    """A finished (or running) test: both copies on one strip."""
    points = race.get("points") or []
    if len(points) < 4:
        raise ValueError("there is nothing to play yet: the test needs a few readings of both copies")
    t0 = float(race.get("ready") or race["started"])
    start, end = t0 + points[0]["t"], t0 + points[-1]["t"]
    step = max(1.0, (end - start) / (len(points) - 1))

    def at(side: str) -> list[float]:  # readings come at almost, not exactly, even times
        out, i = [], 0
        for n in range(len(points)):
            want = points[0]["t"] + n * step
            while i + 1 < len(points) and abs(points[i + 1]["t"] - want) <= abs(points[i]["t"] - want):
                i += 1
            out.append(_num(points[i][side]))
        return out

    metric, verdict = str(race.get("metric") or ""), race.get("verdict") or {}
    title, unit = next(((t, u) for m, t, u in STRIPS if m == metric), (metric.replace("_", " ").capitalize(), ""))
    return _finish({
        "title": f"The test of a fix for {race['workload'].split('/')[-1]}",
        "where": f"{race['workload']}: {race.get('what') or 'one change'}. Two copies, the same live traffic.", "start": start, "end": end,
        "strips": [{"name": title, "unit": unit, "from": start, "step": step, "metric": metric, "lines": [
            {"name": "Without the fix", "role": "control", "values": at("same")},
            {"name": "With the fix", "role": "pen", "values": at("fix")}]}],
        "traffic": [], "events": [], "closing": verdict.get("sentence") or ""})


def _last_line(logs) -> str:
    from backend.harness.casualties import telling_line

    try:
        lines = json.loads(logs) if isinstance(logs, str) and logs.startswith("[") else str(logs or "").splitlines()
    except ValueError:
        lines = []
    return telling_line([str(x) for x in lines])[:200]


def _finish(film: dict) -> dict:
    offset = time.localtime(film["end"]).tm_gmtoff or 0
    sign = "+" if offset >= 0 else "-"
    film["events"].sort(key=lambda e: e["at"])
    return {**film, "offset": offset, "zone": f"UTC{sign}{abs(offset) // 3600:02d}:{abs(offset) % 3600 // 60:02d}"}


def render(film: dict) -> str:
    """The film as one HTML page. Everything from the cluster enters as data and is drawn as text, never as markup."""
    import html

    data = json.dumps(film, separators=(",", ":"), default=str).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace(
        "\u2029", "\\u2029")
    return PAGE.replace("{{title}}", html.escape(film["title"])).replace("{{data}}", data)


def make(namespace: str = "", deployment: str = "", hours: float = 6, sid: str = "", show: bool = True) -> dict:
    from . import guard_context as C
    from . import race as R

    if sid:
        race = R.find(sid)
        if race is None:
            raise ValueError(f"no test {sid} was recorded on this machine")
        film, name = of_test(race), sid
    else:
        film, name = collect(namespace, deployment, hours), f"{namespace}-{deployment}-{time.strftime('%Y%m%d-%H%M')}"
    path = Path(C.home()) / "films" / f"{re.sub(r'[^A-Za-z0-9_.-]', '-', name)}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(film), encoding="utf-8")
    opened = False
    if show:
        import webbrowser

        try:
            opened = webbrowser.open(path.as_uri())
        except Exception:  # noqa: BLE001 - no browser here
            pass
    quotes = any(e["kind"] == "death" and e["more"] for e in film["events"])
    return {"file": str(path), "opened": opened, "title": film["title"], "deaths": sum(e["kind"] == "death" for e in film["events"]),
            "changes": sum(e["kind"] == "change" for e in film["events"]), "strips": [s["name"] for s in film["strips"]],
            "before_sharing": "It is one file that works offline. " + (
                "It quotes a log line for each death, with known secret formats masked: have the person look it over first."
                if quotes else "It has the workload's name, its metrics and what was changed.")}


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{title}}</title>
<style>
:root{--paper:#eef2ec;--sheet:#f6f8f3;--grid:#dbe3d5;--major:#c2cebc;--ink:#17211b;--ink2:#4b5850;--pen:#1d45c4;--harm:#c2381f;--control:#78837c;
 --sans:'Archivo','Segoe UI',system-ui,-apple-system,sans-serif}
@media (prefers-color-scheme:dark){:root{--paper:#101713;--sheet:#18211c;--grid:#232e28;--major:#34423a;--ink:#e6ece4;--ink2:#a3b0a7;--pen:#6f8cf5;
 --harm:#e0603f;--control:#8d998f}}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.5 var(--sans)}
main{max-width:1180px;margin:0 auto;padding:clamp(20px,4vw,48px) clamp(14px,3vw,36px) 64px}
h1{font-size:clamp(28px,4.6vw,52px);line-height:1.04;letter-spacing:-.022em;font-weight:680;margin:0 0 10px;max-width:20ch;text-wrap:balance}
.where{color:var(--ink2);margin:0 0 26px;max-width:70ch}
#paper{position:relative;background:var(--sheet);border:1px solid var(--major);border-radius:3px;overflow:hidden}
canvas{display:block;width:100%;touch-action:pan-y}
#said{min-height:3em;margin:14px 0 4px;max-width:78ch;font-size:17px}
#said b{font-weight:650}#said .last{display:block;color:var(--ink2);font-size:15px;overflow-wrap:anywhere}
.desk{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center;margin-top:14px}
button{font:inherit;color:var(--ink);background:var(--sheet);border:1px solid var(--major);border-radius:3px;padding:8px 15px;cursor:pointer;min-height:42px}
button.main{background:var(--ink);color:var(--paper);border-color:var(--ink);min-width:118px;font-weight:600}
button:focus-visible,input:focus-visible,summary:focus-visible{outline:3px solid var(--pen);outline-offset:2px}
input[type=range]{flex:1 1 240px;accent-color:var(--pen);height:42px;min-width:0}
#clock{font-variant-numeric:tabular-nums;min-width:8.5ch;font-weight:600}
h2{font-size:20px;margin:44px 0 8px;font-weight:650;letter-spacing:-.01em}
ol{list-style:none;margin:0;padding:0;border-top:1px solid var(--major)}
ol button{display:grid;grid-template-columns:9.5ch 11rem 1fr;gap:4px 16px;width:100%;text-align:left;border:0;border-bottom:1px solid var(--grid);border-radius:0;background:none;padding:10px 4px;align-items:baseline}
ol button:hover{background:var(--sheet)}
ol time{font-variant-numeric:tabular-nums;color:var(--ink2)}
ol .k{font-weight:600}ol .death .k::before{content:"\2715\00a0";color:var(--harm)}ol .change .k::before{content:"\25B2\00a0";color:var(--ink2)}
ol .m{color:var(--ink2);overflow-wrap:anywhere}
details{margin-top:28px;color:var(--ink2)}summary{cursor:pointer;padding:6px 0}
.wrap{overflow-x:auto}table{border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums}
th,td{text-align:right;padding:4px 16px 4px 0;border-bottom:1px solid var(--grid)}th:first-child,td:first-child{text-align:left}
footer{margin-top:44px;color:var(--ink2);font-size:14px;max-width:74ch}
@media (max-width:640px){ol button{grid-template-columns:9ch 1fr}ol .m{grid-column:1/-1}}
</style>
</head>
<body>
<main>
<h1 id="title"></h1>
<p class="where" id="where"></p>
<div id="paper"><canvas id="c" role="img" aria-label="Chart recording. The same readings are in the table below."></canvas></div>
<p id="said" aria-live="polite"></p>
<div class="desk">
<button class="main" id="play">Play</button>
<button id="sound" aria-pressed="false">Sound is off</button>
<input type="range" id="at" min="0" max="1000" value="0" aria-label="Position in the recording">
<span id="clock"></span>
</div>
<section id="list"><h2>What happened</h2><ol id="events"></ol></section>
<details><summary>The readings as a table</summary><div class="wrap"><table id="table"></table></div></details>
<footer id="foot"></footer>
</main>
<script type="application/json" id="film">{{data}}</script>
<script>
(function(){
"use strict";
var F=JSON.parse(document.getElementById("film").textContent),$=function(i){return document.getElementById(i)};
var SPAN=F.end-F.start,LONG=26,PULL=.9,PEN=.74,WIN=.2,still=matchMedia("(prefers-reduced-motion: reduce)").matches;
var pos=still?1:0,playing=false,before=0,hover=null,audio=null,loud=false,W=0,H=0,TOP=F.events.length?74:16,GUT=58,EACH=150,GAP=40;
var c=$("c"),g=c.getContext("2d"),col={};
function two(n){return(n<10?"0":"")+n}
function local(t){return new Date((t+F.offset)*1000)}
function clock(t,day){var d=local(t),s=two(d.getUTCHours())+":"+two(d.getUTCMinutes())+(SPAN<3600?":"+two(d.getUTCSeconds()):"");
 return day?["Sun","Mon","Tue","Wed","Thu","Fri","Sat"][d.getUTCDay()]+" "+s:s}
function num(v){return v==null?"no data":(Math.abs(v)>=100?Math.round(v).toLocaleString("en"):String(+v.toPrecision(3)))}
function nice(m){if(!(m>0))return 1;var p=Math.pow(10,Math.floor(Math.log10(m))),n=m/p;return[1,1.2,1.5,2,2.5,3,4,5,6,8,10].filter(function(k){return n<=k+1e-9})[0]*p}
$("title").textContent=F.title;
$("where").textContent=F.where.replace(/\.?$/,".")+" "+clock(F.start,true)+" to "+clock(F.end,true)+" ("+F.zone+").";
$("foot").textContent="Made by Sniffdog from what was recorded. It shows what happened and when. It does not say why.";
F.strips.forEach(function(s){var m=0;s.lines.forEach(function(l){l.values.forEach(function(v){if(v!=null&&v>m)m=v})});s.top=s.unit==="%"&&m>50&&m<=100?100:nice(m*1.04)});
function ease(x){return x<.5?4*x*x*x:1-Math.pow(-2*x+2,3)/2}
/* the recorder: up to PULL the pen stands still and the paper runs; after it the paper is pulled back to show everything */
function view(p){
 var run=Math.min(1,p/PULL),now=F.start+run*SPAN,w=SPAN*WIN,a=now-w*PEN,b=a+w;
 if(p>PULL){var k=ease((p-PULL)/(1-PULL));a+=(F.start-a)*k;b+=(F.end+SPAN*.015-b)*k}
 return{now:now,a:a,b:b}}
function where(t){return Math.max(0,Math.min(PULL,(t-F.start)/SPAN*PULL))}
function size(){W=$("paper").clientWidth;EACH=W<640?120:150;H=TOP+F.strips.length*(EACH+GAP)+6;if(!F.strips.length)H=TOP+60;
 var d=window.devicePixelRatio||1;c.width=W*d;c.height=H*d;c.style.height=H+"px";g.setTransform(d,0,0,d,0,0);
 var s=getComputedStyle(document.documentElement);["sheet","grid","major","ink","ink2","pen","harm","control"].forEach(function(n){col[n]=s.getPropertyValue("--"+n).trim()});draw()}
function tick(w){var o=[5,10,30,60,300,600,900,1800,3600,7200,10800,21600,43200,86400],n=Math.max(3,W/130);for(var i=0;i<o.length;i++)if(w/o[i]<=n)return o[i];return 172800}
function value(s,l,t){var i=Math.round((t-s.from)/s.step);return i<0||i>=l.values.length?null:l.values[i]}
function text(t,x,y,f,fill,al){g.font=f;g.fillStyle=fill;g.textAlign=al||"left";g.fillText(t,x,y)}
var SANS=getComputedStyle(document.body).fontFamily;
function draw(){
 var v=view(pos),x=function(t){return GUT+(t-v.a)/(v.b-v.a)*(W-GUT)};
 g.clearRect(0,0,W,H);g.fillStyle=col.sheet;g.fillRect(0,0,W,H);
 var st=tick(v.b-v.a),bottom=H-6,t0=Math.ceil((v.a+F.offset)/st)*st-F.offset;
 g.save();g.beginPath();g.rect(GUT,0,W-GUT,H);g.clip();g.lineWidth=1;
 for(var m=t0-st;m<v.b;m+=st/5){g.strokeStyle=col.grid;g.beginPath();g.moveTo(Math.round(x(m))+.5,TOP);g.lineTo(Math.round(x(m))+.5,bottom);g.stroke()}
 for(var t=t0;t<v.b;t+=st){if(t<F.start-1||t>F.end+1)continue;g.strokeStyle=col.major;g.beginPath();g.moveTo(Math.round(x(t))+.5,TOP);g.lineTo(Math.round(x(t))+.5,bottom);g.stroke();
  if(F.strips.length&&x(t)+46<W)text(clock(t),x(t)+5,TOP+EACH+16,"12px "+SANS,col.ink2)}
 g.restore();
 g.save();g.beginPath();g.rect(GUT,0,W-GUT,H);g.clip();
 F.events.forEach(function(e){if(e.at>v.now+1)return;var ex=x(e.at);if(ex<GUT||ex>W)return;
  var ink=e.kind==="death"?col.harm:col.ink2;g.strokeStyle=ink;g.lineWidth=e.kind==="death"?2:1;g.globalAlpha=e.kind==="death"?.8:.7;g.setLineDash(e.kind==="death"?[]:[3,3]);
  g.beginPath();g.moveTo(ex,TOP-8);g.lineTo(ex,bottom);g.stroke();g.setLineDash([]);g.globalAlpha=1;});g.restore();
 F.strips.forEach(function(s,i){
  var y0=TOP+i*(EACH+GAP),y=function(q){return y0+EACH-q/s.top*(EACH-26)};
  g.strokeStyle=col.major;g.beginPath();g.moveTo(GUT,y0+EACH+.5);g.lineTo(W,y0+EACH+.5);g.stroke();
  [0,.5,1].forEach(function(f){var yy=y(s.top*f);if(f){g.strokeStyle=col.grid;g.beginPath();g.moveTo(GUT,Math.round(yy)+.5);g.lineTo(W,Math.round(yy)+.5);g.stroke()}
   text(num(s.top*f)+(s.unit==="%"?"%":""),GUT-8,yy+4,"12px "+SANS,col.ink2,"right")});
  g.save();g.beginPath();g.rect(GUT,y0-4,W-GUT,EACH+8);g.clip();
  s.lines.forEach(function(l){
   g.strokeStyle=l.role==="control"?col.control:col.pen;g.lineWidth=2;g.lineJoin="round";g.setLineDash(l.role==="control"?[6,4]:[]);g.beginPath();var on=false,lx=0,ly=0;
   var i0=Math.max(0,Math.floor((v.a-s.from)/s.step)-1),i1=Math.min(l.values.length-1,Math.floor((v.now-s.from)/s.step+1e-6));
   for(var j=i0;j<=i1;j++){var q=l.values[j];if(q==null){on=false;continue}lx=x(s.from+j*s.step);ly=y(q);if(on)g.lineTo(lx,ly);else{g.moveTo(lx,ly);on=true}}
   g.stroke();g.setLineDash([]);
   if(on){g.fillStyle=col.sheet;g.beginPath();g.arc(lx,ly,7,0,7);g.fill();g.fillStyle=l.role==="control"?col.control:col.pen;g.beginPath();g.arc(lx,ly,5,0,7);g.fill()}});
  g.restore();
  /* names and the reading under the pen (or under the pointer) */
  var look=hover!=null?hover:v.now,wx=GUT+10;
  g.font="600 14px "+SANS;var head=s.name,hw=g.measureText(head).width;g.fillStyle=col.sheet;g.globalAlpha=.86;g.fillRect(wx-4,y0+1,Math.min(W-GUT-12,hw+(s.lines.length>1?330:110)),21);g.globalAlpha=1;
  text(head,wx,y0+16,"600 14px "+SANS,col.ink);wx+=hw+14;
  s.lines.forEach(function(l){var n=value(s,l,look),lab=(l.name?l.name+" ":"")+num(n)+(n==null?"":s.unit);
   if(s.lines.length>1){g.strokeStyle=l.role==="control"?col.control:col.pen;g.lineWidth=3;g.setLineDash(l.role==="control"?[5,3]:[]);g.beginPath();g.moveTo(wx,y0+11.5);g.lineTo(wx+16,y0+11.5);g.stroke();g.setLineDash([]);wx+=22}
   text(lab,wx,y0+16,"14px "+SANS,col.ink2);wx+=g.measureText(lab).width+18})});
 /* stamps */
 var rows=[-1e9,-1e9,-1e9];g.save();g.beginPath();g.rect(GUT,0,W-GUT,H);g.clip();
 F.events.forEach(function(e){if(e.at>v.now+1)return;var ex=x(e.at);if(ex<GUT-160||ex>W+10)return;
  g.font="650 13px "+SANS;var tw=g.measureText(e.what).width,r=-1;for(var i=0;i<3;i++)if(ex>rows[i]+6){r=i;break}
  if(r<0||ex+tw+14>W&&ex+tw+14>W+tw)return;rows[r]=ex+tw+14;
  var fresh=Math.max(0,1-(v.now-e.at)/(SPAN*WIN*.06)),sc=playing&&pos<PULL?1+fresh*.5:1;
  g.save();g.translate(ex+2,9+r*20);g.scale(sc,sc);
  if(e.kind==="death"){g.fillStyle=col.harm;g.fillRect(0,0,tw+10,17);text(e.what,5,13,"650 13px "+SANS,col.sheet)}
  else{g.fillStyle=col.sheet;g.fillRect(0,0,tw+10,17);g.strokeStyle=col.ink2;g.lineWidth=1;g.strokeRect(.5,.5,tw+9,16);text(e.what,5,13,"600 13px "+SANS,col.ink)}
  g.restore()});
 if(hover!=null){g.strokeStyle=col.ink;g.lineWidth=1;g.beginPath();g.moveTo(Math.round(x(hover))+.5,TOP);g.lineTo(Math.round(x(hover))+.5,bottom);g.stroke()}
 else if(pos<PULL){g.strokeStyle=col.ink;g.lineWidth=1;g.globalAlpha=.35;g.beginPath();g.moveTo(Math.round(x(v.now))+.5,TOP);g.lineTo(Math.round(x(v.now))+.5,bottom);g.stroke();g.globalAlpha=1}
 g.restore();
 $("clock").textContent=clock(hover!=null?hover:v.now,SPAN>43200);if(document.activeElement!==$("at")||playing)$("at").value=Math.round(pos*1000)}
var saidFor=null;
function say(){var v=view(pos),last=null;F.events.forEach(function(e){if(e.at<=v.now+1)last=e});
 var box=$("said"),key=pos>=1?"end":last?last.at+last.what+last.more:"none";if(key===saidFor)return;saidFor=key;box.textContent="";
 if(pos>=1&&F.closing){var f=document.createElement("b");f.textContent=F.closing;box.appendChild(f);return}
 if(!last)return;var b=document.createElement("b");b.textContent=clock(last.at,SPAN>43200)+"  "+last.what;box.appendChild(b);
 if(last.more){var s=document.createElement("span");s.className="last";s.textContent=(last.kind==="death"?"Last words: ":"")+last.more;box.appendChild(s)}}
function frame(n){if(!playing)return;var was=pos;pos=Math.min(1,pos+(n-before)/1000/LONG);before=n;hover=null;
 F.events.forEach(function(e){var p=where(e.at);if(e.kind==="death"&&p>was&&p<=pos)thud()});
 tune();draw();say();if(pos>=1)stop();else requestAnimationFrame(frame)}
function start(){if(pos>=1)pos=0;playing=true;before=performance.now();$("play").textContent="Pause";if(audio&&loud)audio.x.resume();requestAnimationFrame(frame)}
function stop(){playing=false;$("play").textContent=pos>=1?"Play again":"Play";tune()}
function go(p){pos=p;hover=null;tune();draw();say();if(!playing)$("play").textContent=pos>=1?"Play again":"Play"}
/* sound: the note is latency, the sour second note is errors, the beat is traffic, a thud is a death */
function find(m){return F.strips.filter(function(s){return s.metric===m})[0]}
function middle(s){var k=s.lines[0].values.filter(function(q){return q!=null}).sort(function(a,b){return a-b});return k[k.length>>1]||1}
function make(){var X=window.AudioContext||window.webkitAudioContext;if(!X)return null;var x=new X(),out=x.createGain(),o=x.createOscillator(),s=x.createOscillator(),sg=x.createGain(),og=x.createGain();
 out.gain.value=0;out.connect(x.destination);o.type="sine";s.type="triangle";og.gain.value=.16;sg.gain.value=0;o.connect(og);og.connect(out);s.connect(sg);sg.connect(out);o.start();s.start();return{x:x,out:out,o:o,s:s,sg:sg,beat:0}}
function hit(f,len,vol){var x=audio.x,o=x.createOscillator(),q=x.createGain(),n=x.currentTime;o.frequency.setValueAtTime(f,n);o.frequency.exponentialRampToValueAtTime(f*.5,n+len);q.gain.setValueAtTime(vol,n);q.gain.exponentialRampToValueAtTime(.0001,n+len);o.connect(q);q.connect(audio.out);o.start();o.stop(n+len)}
function thud(){if(audio&&loud)hit(70,.5,.9)}
function tune(){if(!audio)return;var x=audio.x,n=x.currentTime,v=view(pos).now;audio.out.gain.setTargetAtTime(playing&&loud&&pos<PULL?.55:0,n,.05);if(!playing||!loud)return;
 var l=find("p99_latency"),e=find("error_rate"),f=196;if(l){l.mid=l.mid||middle(l);var q=value(l,l.lines[0],v)||l.mid;f=196*Math.pow(2,Math.min(1,Math.max(0,Math.log2(Math.max(1,q/l.mid))/2)))}
 audio.o.frequency.setTargetAtTime(f,n,.04);audio.s.frequency.setTargetAtTime(f*1.06,n,.04);
 var bad=e?Math.min(1,(value(e,e.lines[e.lines.length-1],v)||0)/10):0;audio.sg.gain.setTargetAtTime(bad*.26,n,.04);
 var s0=F.strips[0];if(F.traffic.length&&s0){var i=Math.round((v-s0.from)/s0.step),r=F.traffic[i]||0,m=tune.m||(tune.m=Math.max.apply(null,F.traffic.filter(function(z){return z!=null}).concat([1e-9])));
  if(r>0&&n>audio.beat){hit(88,.12,.34);audio.beat=n+1/(1+4*Math.min(1,r/m))}}}
$("play").onclick=function(){playing?stop():start()};
$("sound").onclick=function(){if(!audio)audio=make();if(!audio){this.textContent="No sound here";return}loud=!loud;audio.x.resume();this.textContent=loud?"Sound is on":"Sound is off";this.setAttribute("aria-pressed",String(loud));tune()};
$("at").oninput=function(){if(playing)stop();go(this.value/1000)};
c.onpointermove=function(e){if(playing)return;var r=c.getBoundingClientRect(),v=view(pos),px=e.clientX-r.left;if(px<GUT){hover=null}else hover=Math.min(v.now,Math.max(F.start,v.a+(px-GUT)/(W-GUT)*(v.b-v.a)));draw()};
c.onpointerleave=function(){hover=null;draw()};
if(!F.events.length)$("list").hidden=true;
F.events.forEach(function(e){var li=document.createElement("li"),b=document.createElement("button");li.className=e.kind;
 [["time",clock(e.at,true),""],["span",e.what,"k"],["span",e.more,"m"]].forEach(function(p){var n=document.createElement(p[0]);n.textContent=p[1];if(p[2])n.className=p[2];b.appendChild(n)});
 b.onclick=function(){if(playing)stop();go(where(e.at));$("paper").scrollIntoView({block:"center",behavior:still?"auto":"smooth"})};li.appendChild(b);$("events").appendChild(li)});
(function(){var t=$("table"),r=t.insertRow(),n=40;function cell(row,s,h){var x=document.createElement(h?"th":"td");x.textContent=s;row.appendChild(x)}
 cell(r,"Time",1);F.strips.forEach(function(s){s.lines.forEach(function(l){cell(r,s.name+(l.name?", "+l.name.toLowerCase():""),1)})});
 for(var i=0;i<=n;i++){var q=F.start+SPAN*i/n;r=t.insertRow();cell(r,clock(q,true));F.strips.forEach(function(s){s.lines.forEach(function(l){var k=value(s,l,q);cell(r,num(k)+(k==null?"":s.unit))})})}})();
addEventListener("resize",size);matchMedia("(prefers-color-scheme: dark)").addEventListener("change",size);size();say();
window.film={go:go,play:start};
})();
</script>
</body>
</html>
"""
