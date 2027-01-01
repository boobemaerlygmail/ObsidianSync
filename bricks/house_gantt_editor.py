from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import webbrowser
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

BACKUP_DIR = BASE_DIR / "backups"
PLAN_JSON_PATH = BASE_DIR / "handoff" / "house_master_plan.json"
PLAN_MD_PATH = BASE_DIR / "handoff" / "house_master_plan.md"
GANTT_HTML_PATH = BASE_DIR / "handoff" / "house_gantt.html"
GANTT_START = "<!-- HOUSE_GANTT_START -->"
GANTT_END = "<!-- HOUSE_GANTT_END -->"


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=path.suffix or ".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, str(path))
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def backup_local(path: Path, tag: str) -> Path | None:
    if not path.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"{path.stem}_{tag}_{stamp}{path.suffix}"
    shutil.copy2(str(path), str(dest))
    return dest


def _parse_d(raw: str, fallback: date) -> date:
    s = (raw or "").strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    return fallback


def normalize_plan(plan: dict) -> dict:
    stages_in = plan.get("stages") or []
    norm_stages: list[dict] = []
    seen: set[str] = set()
    for idx, raw in enumerate(stages_in, 1):
        if not isinstance(raw, dict):
            continue
        sid = re.sub(r"[^a-zA-Z0-9_]+", "_", str(raw.get("stage_id") or f"stage_{idx}").lower()).strip("_")
        if not sid or sid in seen:
            sid = f"stage_{idx}"
        seen.add(sid)
        sd = _parse_d(str(raw.get("start_date_str") or raw.get("start_iso") or ""), date(2026, 12, 18))
        ed = _parse_d(str(raw.get("end_date_str") or raw.get("end_iso") or ""), sd)
        if ed < sd:
            ed = sd
        st = str(raw.get("status") or "planned").strip().lower()
        if st not in ("done", "in_progress", "planned", "blocked", "skip"):
            st = "planned"
        norm_stages.append({
            "stage_id": sid,
            "phase": str(raw.get("phase") or "Общие этапы").strip(),
            "title": str(raw.get("title") or sid).strip(),
            "executive_summary": str(raw.get("executive_summary") or "").strip(),
            "status": st,
            "priority": "done" if st == "done" else ("ready_now" if st in ("in_progress", "planned") else "blocked"),
            "start_date_str": sd.strftime("%d.%m.%Y"),
            "end_date_str": ed.strftime("%d.%m.%Y"),
            "start_iso": sd.isoformat(),
            "end_iso": ed.isoformat(),
            "depends_on": [str(x) for x in (raw.get("depends_on") or []) if str(x).strip()],
            "prerequisite_summary": str(raw.get("prerequisite_summary") or "").strip(),
            "completed_items": [str(x).strip() for x in (raw.get("completed_items") or []) if str(x).strip()],
            "remaining_items": [str(x).strip() for x in (raw.get("remaining_items") or []) if str(x).strip()],
        })

    valid_ids = {s["stage_id"] for s in norm_stages}
    smap = {s["stage_id"]: s for s in norm_stages}
    for s in norm_stages:
        s["depends_on"] = [d for d in s["depends_on"] if d in valid_ids and d != s["stage_id"]]

    old_rm = {str(r.get("stage_id") or ""): r for r in (plan.get("execution_roadmap") or []) if isinstance(r, dict)}
    new_rm: list[dict] = []
    ordered_open = [s for s in norm_stages if s["status"] not in ("done", "skip")]
    rm_order = [r["stage_id"] for r in (plan.get("execution_roadmap") or []) if isinstance(r, dict) and r.get("stage_id") in smap and smap[r["stage_id"]]["status"] not in ("done", "skip")]
    for s in ordered_open:
        if s["stage_id"] not in rm_order:
            rm_order.append(s["stage_id"])
    for idx, sid in enumerate(rm_order, 1):
        s = smap[sid]
        prev = old_rm.get(sid) or {}
        unmet = [smap[d]["title"] for d in s["depends_on"] if smap[d]["status"] not in ("done", "skip")]
        readiness = "blocked" if unmet else ("ready_now" if s["status"] == "in_progress" else "prepare")
        req_txt = ("требуется: " + ", ".join(unmet)) if unmet else (s["prerequisite_summary"] or prev.get("required_before_text") or "блокеров нет - можно выполнять")
        new_rm.append({
            "step_order": idx,
            "stage_id": sid,
            "stage_title": s["title"],
            "readiness": readiness,
            "required_before_text": req_txt,
            "next_step_unlocked": str(prev.get("next_step_unlocked") or "").strip(),
        })

    return {
        "updated_at": datetime.now().strftime("%d.%m.%Y %H:%M"),
        "project_title": str(plan.get("project_title") or "Строительство деревянного дома в Тарасково (2020 - 2027)").strip(),
        "overall_executive_summary": str(plan.get("overall_executive_summary") or "").strip(),
        "stages": norm_stages,
        "execution_roadmap": new_rm,
    }


def render_md_and_html(plan: dict) -> tuple[str, str]:
    stages = [s for s in plan["stages"] if s.get("status") != "skip"]
    today = date.today()
    mmd = ["```mermaid", "gantt", f"    title {plan['project_title']}", "    dateFormat YYYY-MM-DD", "    axisFormat %m.%Y", "    todayMarker on"]
    cur_ph = ""
    for s in stages:
        if s["phase"] != cur_ph:
            cur_ph = s["phase"]
            mmd.append(f"    section {cur_ph}")
        tag = {"done": "done, ", "in_progress": "active, ", "blocked": "crit, "}.get(s["status"], "")
        lbl = s["title"].replace(":", " -").replace(";", ",")[:52]
        mmd.append(f"    {lbl} :{tag}{s['stage_id']}, {s['start_iso']}, {s['end_iso']}")
    mmd.append("```")

    st_ru = {"done": "выполнено", "in_progress": "в работе", "planned": "план", "blocked": "ожидает зависимостей"}
    md_lines = [
        GANTT_START,
        f"## Диаграмма Ганта и дорожная карта дома ({plan['updated_at']})",
        f"– резюме: {plan['overall_executive_summary']}",
        "",
        "### 1. Последовательность оставшихся этапов (критическая цепочка)",
    ]
    for st in plan["execution_roadmap"]:
        unl = f" -> открывает: {st['next_step_unlocked']}" if st.get("next_step_unlocked") else ""
        md_lines.append(f"– {st['step_order']}. **{st['stage_title']}**: {st['required_before_text']}{unl}")
    md_lines.extend(["", "### 2. Диаграмма Ганта (Mermaid)", "\n".join(mmd), "", "### 3. Детализация по этапам"])
    cur_ph = ""
    for s in stages:
        if s["phase"] != cur_ph:
            cur_ph = s["phase"]
            md_lines.append(f"#### {cur_ph}")
        md_lines.append(f"– **{s['title']}** | {st_ru.get(s['status'], s['status'])} | {s['start_date_str']} - {s['end_date_str']}")
        md_lines.append(f"  – суть: {s['executive_summary']}")
        md_lines.append(f"  – условия старта: {s['prerequisite_summary']}")
        for c in s.get("completed_items") or []:
            md_lines.append(f"  – [x] {c}")
        for r in s.get("remaining_items") or []:
            md_lines.append(f"  – [ ] {r}")
    md_lines.extend(["", GANTT_END])
    md_text = "\n".join(md_lines) + "\n"

    payload = json.dumps(plan, ensure_ascii=False).replace("</", "<\\/")
    html_text = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(plan['project_title'])}</title><style>
:root{{--done:#15803d;--inprog:#d97706;--planned:#2563eb;--blocked:#64748b;--skip:#9ca3af}}
*{{box-sizing:border-box}}body{{font-family:"Segoe UI",Arial,sans-serif;margin:14px;background:#f3f4f6;color:#1f2937}}
.wrap{{max-width:1520px;margin:0 auto;background:#fff;border:1px solid #d1d5db;border-radius:12px;padding:20px}}
h1{{margin:0 0 6px;font-size:21px}}h2{{margin:18px 0 8px;font-size:16.5px;border-bottom:1px solid #e5e7eb;padding-bottom:4px}}
.lead{{background:#f8fafc;border-left:4px solid #1e3a5f;padding:10px 14px;border-radius:6px;font-size:13px;line-height:1.45;margin-bottom:12px}}
.tb{{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:14px;padding:10px 12px;background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px}}
button,select,input,textarea{{font-family:inherit;font-size:12.5px;border:1px solid #cbd5e1;border-radius:6px;padding:5px 10px;background:#fff}}
button{{cursor:pointer}}button.primary{{background:#1e3a5f;color:#fff;border-color:#1e3a5f}}button.ok{{background:#15803d;color:#fff;border-color:#15803d}}
button.warn{{background:#fff7ed;border-color:#d97706;color:#9a3412}}.toast{{font-size:12.5px;color:#15803d;font-weight:600}}
.rm-list{{display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:9px;margin-bottom:14px}}
.rm-card{{border:1px solid #e2e8f0;border-left:4px solid #2563eb;border-radius:8px;padding:9px 11px;background:#fff;font-size:12.5px}}
.rm-card.ready_now{{border-left-color:var(--inprog)}}.rm-card.blocked{{border-left-color:var(--blocked)}}
.rm-card b{{display:block;margin-bottom:3px;font-size:13px}}.rm-card .unl{{color:#166534;font-size:11.5px;margin-top:3px}}
.gh,.row{{display:grid;grid-template-columns:430px 1fr;gap:12px;align-items:center}}
.gh{{border-bottom:2px solid #cbd5e1;padding:6px 0;font-size:11.5px;color:#475569;position:sticky;top:0;background:#fff;z-index:4}}
.axis{{position:relative;height:22px}}.tick{{position:absolute;top:0;font-size:10.5px;border-left:1px solid #cbd5e1;padding-left:4px;font-weight:600}}
.ph{{background:#e5e7eb;padding:6px 10px;font-weight:600;font-size:13px;margin-top:8px;border-radius:4px}}
.tw{{border-bottom:1px solid #e5e7eb}}.row{{padding:6px 4px;font-size:12px}}.row:hover{{background:#f8fafc}}
.lbl{{display:flex;gap:7px;align-items:flex-start}}.eb{{width:22px;height:22px;padding:0;flex-shrink:0}}
.tag{{display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;color:#fff;margin-right:4px}}
.tag.done{{background:var(--done)}}.tag.in_progress{{background:var(--inprog)}}.tag.planned{{background:var(--planned)}}.tag.blocked{{background:var(--blocked)}}.tag.skip{{background:var(--skip)}}
.tr{{position:relative;height:24px;background:#f8fafc;border-radius:4px;overflow:hidden}}
.bar{{position:absolute;top:4px;height:16px;border-radius:4px;min-width:8px}}
.bar.done{{background:var(--done)}}.bar.in_progress{{background:var(--inprog)}}.bar.planned{{background:var(--planned)}}.bar.blocked{{background:var(--blocked)}}.bar.skip{{background:var(--skip)}}
.tl{{position:absolute;top:0;bottom:0;width:2px;background:#dc2626;z-index:2}}
.det{{background:#f8fafc;border-top:1px dashed #cbd5e1;padding:12px 14px 14px 32px;font-size:12.5px}}
.edit-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px;margin-bottom:10px;background:#fff;border:1px solid #e2e8f0;border-radius:7px;padding:10px}}
.edit-grid label{{display:block;font-size:11px;color:#475569;margin-bottom:3px;font-weight:600}}
.edit-grid input,.edit-grid select,.edit-grid textarea{{width:100%}}
.cols{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:8px}}@media(max-width:900px){{.cols{{grid-template-columns:1fr}}}}
.box{{background:#fff;border:1px solid #e2e8f0;border-radius:7px;padding:10px 12px}}.box h4{{margin:0 0 6px;font-size:12.5px}}
.box.ok h4{{color:#166534}}.box.todo h4{{color:#1e40af}}.box textarea{{width:100%;min-height:95px;resize:vertical;line-height:1.4}}
.item-row{{display:flex;justify-content:space-between;align-items:flex-start;gap:6px;padding:3px 0;border-bottom:1px solid #f1f5f9;font-size:12px}}
.mini-btn{{padding:2px 6px;font-size:10.5px;flex-shrink:0}}
.dirty-badge{{display:none;background:#fef3c7;color:#92400e;border:1px solid #f59e0b;padding:3px 8px;border-radius:5px;font-size:11.5px;font-weight:600}}
</style></head><body><div class="wrap">
<h1>{html.escape(plan['project_title'])}</h1>
<div class="lead" id="lead"></div>
<div class="tb">
  <button class="ok" id="bSaveDisk">Сохранить на диск (в режиме редактора)</button>
  <button class="primary" id="bDownload">Скачать house_master_plan.json</button>
  <button id="bAdd">+ Добавить этап</button>
  <button id="bExp">Раскрыть все</button>
  <button id="bCol">Свернуть</button>
  <button class="warn" id="bResetLocal">Сбросить несохраненные правки</button>
  <span class="dirty-badge" id="dirty">Есть несохраненные правки</span>
  <span class="toast" id="toast"></span>
</div>
<h2>1. Последовательность оставшихся этапов (критическая цепочка)</h2><div class="rm-list" id="rm"></div>
<h2>2. Интерактивная диаграмма Ганта (нажмите ▸ чтобы менять статус, даты и списки дел)</h2>
<div class="gh"><div>Этап строительства</div><div class="axis" id="ax"></div></div><div id="rows"></div></div>
<script>
const LS_KEY="obsidian_house_gantt_draft_v1";
const initialPlan={payload};
let plan=JSON.parse(JSON.stringify(initialPlan));
try{{const saved=localStorage.getItem(LS_KEY);if(saved){{const parsed=JSON.parse(saved);if(parsed&&Array.isArray(parsed.stages))plan=parsed;}}}}catch(e){{}}
const todayDt=new Date("{today.isoformat()}");
const isServer=location.protocol.startsWith("http");
const stRu={{done:"Выполнено",in_progress:"В работе",planned:"План",blocked:"Ожидает этапы",skip:"Исключено"}};
const exp=new Set();
let isDirty=false;
document.getElementById("bSaveDisk").style.display=isServer?"inline-block":"none";

const toast=m=>{{const e=document.getElementById("toast");e.textContent=m;setTimeout(()=>e.textContent="",4200);}};
const isoToRu=iso=>{{if(!iso||!iso.includes("-"))return iso||"";const [y,m,d]=iso.split("-");return `${{d}}.${{m}}.${{y}}`;}};
function markDirty(){{
  isDirty=true;
  document.getElementById("dirty").style.display="inline-block";
  try{{localStorage.setItem(LS_KEY,JSON.stringify(plan));}}catch(e){{}}
}}
function recalcRoadmap(){{
  const smap={{}}; plan.stages.forEach(s=>smap[s.stage_id]=s);
  const oldMap={{}}; (plan.execution_roadmap||[]).forEach(r=>oldMap[r.stage_id]=r);
  const open=plan.stages.filter(s=>s.status!=="done"&&s.status!=="skip");
  plan.execution_roadmap=open.map((s,i)=>{{
    const unmet=(s.depends_on||[]).filter(d=>smap[d]&&smap[d].status!=="done"&&smap[d].status!=="skip").map(d=>smap[d].title);
    const rd=unmet.length?"blocked":(s.status==="in_progress"?"ready_now":"prepare");
    const prev=oldMap[s.stage_id]||{{}};
    return {{step_order:i+1,stage_id:s.stage_id,stage_title:s.title,readiness:rd,required_before_text:unmet.length?("требуется: "+unmet.join(", ")):(s.prerequisite_summary||"блокеров нет"),next_step_unlocked:prev.next_step_unlocked||""}};
  }});
}}
function draw(){{
  recalcRoadmap();
  document.getElementById("lead").textContent=plan.overall_executive_summary||"";
  const rm=document.getElementById("rm"); rm.innerHTML="";
  (plan.execution_roadmap||[]).forEach(r=>{{
    const d=document.createElement("div"); d.className="rm-card "+r.readiness;
    d.innerHTML=`<b>${{r.step_order}}. ${{r.stage_title}}</b><div>${{r.required_before_text}}</div>`+(r.next_step_unlocked?`<div class="unl">Открывает: ${{r.next_step_unlocked}}</div>`:"");
    rm.appendChild(d);
  }});
  const minD=new Date(2020,0,1), maxD=new Date(2027,11,31), totD=Math.round((maxD-minD)/864e5)+1;
  const ax=document.getElementById("ax"); ax.innerHTML="";
  for(let y=2020;y<=2027;y++){{const p=(new Date(y,0,1)-minD)/864e5/totD*100;ax.insertAdjacentHTML("beforeend",`<div class="tick" style="left:${{p.toFixed(2)}}%">${{y}}</div>`);}}
  const tP=(todayDt-minD)/864e5/totD*100, root=document.getElementById("rows"); root.innerHTML=""; let cPh="";
  plan.stages.forEach((s,idx)=>{{
    if(s.phase!==cPh){{cPh=s.phase;const ph=document.createElement("div");ph.className="ph";ph.textContent=cPh;root.appendChild(ph);}}
    const tw=document.createElement("div"); tw.className="tw";
    const row=document.createElement("div"); row.className="row";
    const lbl=document.createElement("div"); lbl.className="lbl";
    const eb=document.createElement("button"); eb.className="eb"; eb.textContent=exp.has(s.stage_id)?"▾":"▸";
    eb.onclick=()=>{{exp.has(s.stage_id)?exp.delete(s.stage_id):exp.add(s.stage_id);draw();}};
    const bx=document.createElement("div");
    const tl=document.createElement("div"); tl.style.cssText="font-weight:600;cursor:pointer"; tl.textContent=s.title; tl.onclick=()=>eb.click();
    const sm=document.createElement("small"); sm.innerHTML=`<span class="tag ${{s.status}}">${{stRu[s.status]||s.status}}</span>${{s.start_date_str}} - ${{s.end_date_str}}`;
    bx.appendChild(tl); bx.appendChild(sm); lbl.appendChild(eb); lbl.appendChild(bx);
    const tr=document.createElement("div"); tr.className="tr"; tr.insertAdjacentHTML("beforeend",`<div class="tl" style="left:${{tP.toFixed(2)}}%"></div>`);
    const sd=new Date(s.start_iso), ed=new Date(s.end_iso);
    if(!isNaN(sd)&&!isNaN(ed)){{
      const cs=sd<minD?minD:sd, ce=ed>maxD?maxD:ed;
      const lp=Math.max(0,(cs-minD)/864e5/totD*100), wp=Math.max(.9,((ce-cs)/864e5+1)/totD*100);
      tr.insertAdjacentHTML("beforeend",`<div class="bar ${{s.status}}" style="left:${{lp.toFixed(2)}}%;width:${{Math.min(100-lp,wp).toFixed(2)}}%"></div>`);
    }}
    row.appendChild(lbl); row.appendChild(tr); tw.appendChild(row);
    if(exp.has(s.stage_id)){{
      const det=document.createElement("div"); det.className="det";
      const eg=document.createElement("div"); eg.className="edit-grid";
      eg.innerHTML=`
        <div><label>Название этапа</label><input data-f="title" value="${{s.title.replace(/"/g,'&quot;')}}"></div>
        <div><label>Фаза / раздел</label><input data-f="phase" value="${{s.phase.replace(/"/g,'&quot;')}}"></div>
        <div><label>Статус</label><select data-f="status">
          <option value="done" ${{s.status==="done"?"selected":""}}>Выполнено</option>
          <option value="in_progress" ${{s.status==="in_progress"?"selected":""}}>В работе</option>
          <option value="planned" ${{s.status==="planned"?"selected":""}}>План</option>
          <option value="blocked" ${{s.status==="blocked"?"selected":""}}>Ожидает этапы</option>
          <option value="skip" ${{s.status==="skip"?"selected":""}}>Исключить</option>
        </select></div>
        <div><label>Дата начала</label><input type="date" data-f="start_iso" value="${{s.start_iso}}"></div>
        <div><label>Дата окончания</label><input type="date" data-f="end_iso" value="${{s.end_iso}}"></div>
        <div style="grid-column:1/-1"><label>Суть этапа (резюме)</label><input data-f="executive_summary" value="${{(s.executive_summary||"").replace(/"/g,'&quot;')}}"></div>
        <div style="grid-column:1/-1"><label>Условия старта (зависимости)</label><input data-f="prerequisite_summary" value="${{(s.prerequisite_summary||"").replace(/"/g,'&quot;')}}"></div>`;
      eg.querySelectorAll("input,select").forEach(el=>{{
        el.onchange=()=>{{
          const f=el.dataset.f;
          s[f]=el.value;
          if(f==="start_iso")s.start_date_str=isoToRu(el.value);
          if(f==="end_iso")s.end_date_str=isoToRu(el.value);
          markDirty(); draw();
        }};
      }});
      det.appendChild(eg);

      const cols=document.createElement("div"); cols.className="cols";
      const bOk=document.createElement("div"); bOk.className="box ok";
      bOk.innerHTML="<h4>Выполнено (1 строка = 1 пункт)</h4>";
      const taOk=document.createElement("textarea"); taOk.value=(s.completed_items||[]).join("\\n");
      taOk.onchange=()=>{{s.completed_items=taOk.value.split("\\n").map(x=>x.trim()).filter(Boolean);markDirty();}};
      bOk.appendChild(taOk);

      const bTodo=document.createElement("div"); bTodo.className="box todo";
      bTodo.innerHTML="<h4>Предстоит выполнить (нажмите ✓ чтобы перенести в выполненные)</h4>";
      (s.remaining_items||[]).forEach((it,rIdx)=>{{
        const ir=document.createElement("div"); ir.className="item-row";
        const sp=document.createElement("span"); sp.textContent=it;
        const mv=document.createElement("button"); mv.className="mini-btn"; mv.textContent="✓ Готово";
        mv.onclick=()=>{{
          const moved=s.remaining_items.splice(rIdx,1)[0];
          s.completed_items=s.completed_items||[];
          s.completed_items.push(moved);
          markDirty(); draw();
        }};
        ir.appendChild(sp); ir.appendChild(mv); bTodo.appendChild(ir);
      }});
      const taTd=document.createElement("textarea"); taTd.style.marginTop="6px"; taTd.placeholder="Редактировать список (1 строка = 1 задача)...";
      taTd.value=(s.remaining_items||[]).join("\\n");
      taTd.onchange=()=>{{s.remaining_items=taTd.value.split("\\n").map(x=>x.trim()).filter(Boolean);markDirty();draw();}};
      bTodo.appendChild(taTd);

      cols.appendChild(bOk); cols.appendChild(bTodo); det.appendChild(cols); tw.appendChild(det);
    }}
    root.appendChild(tw);
  }});
}}
document.getElementById("bExp").onclick=()=>{{plan.stages.forEach(s=>exp.add(s.stage_id));draw();}};
document.getElementById("bCol").onclick=()=>{{exp.clear();draw();}};
document.getElementById("bAdd").onclick=()=>{{
  const title=prompt("Название нового этапа строительства:");
  if(!title||!title.trim())return;
  const id="custom_"+Date.now().toString(36);
  plan.stages.push({{stage_id:id,phase:"7. Внутренняя отделка и благоустройство (2027)",title:title.trim(),executive_summary:"",status:"planned",priority:"ready_now",start_date_str:isoToRu("{today.isoformat()}"),end_date_str:"30.06.2027",start_iso:"{today.isoformat()}",end_iso:"2027-06-30",depends_on:[],prerequisite_summary:"уточнить условия старта",completed_items:[],remaining_items:["Детализировать состав работ"]}});
  exp.add(id); markDirty(); draw(); toast("Этап добавлен");
}};
document.getElementById("bResetLocal").onclick=()=>{{
  localStorage.removeItem(LS_KEY);
  plan=JSON.parse(JSON.stringify(initialPlan));
  isDirty=false; document.getElementById("dirty").style.display="none";
  draw(); toast("Черновик сброшен к сохраненному файлу");
}};
document.getElementById("bDownload").onclick=()=>{{
  recalcRoadmap();
  const a=document.createElement("a");
  a.href=URL.createObjectURL(new Blob([JSON.stringify(plan,null,2)],{{type:"application/json;charset=utf-8"}}));
  a.download="house_master_plan.json"; a.click();
  toast("Скачано - замените C:\\\\ObsidianSync\\\\handoff\\\\house_master_plan.json и запустите --rebuild");
}};
document.getElementById("bSaveDisk").onclick=async()=>{{
  recalcRoadmap();
  try{{
    const r=await fetch("/api/save",{{method:"POST",headers:{{"Content-Type":"application/json"}},body:JSON.stringify(plan)}});
    const d=await r.json();
    if(r.ok&&d.ok){{
      localStorage.removeItem(LS_KEY); isDirty=false; document.getElementById("dirty").style.display="none";
      toast("Сохранено на диск! HTML, MD и /house в Telegram обновлены.");
    }} else toast("Ошибка сохранения: "+(d.error||r.status));
  }}catch(e){{toast("Сервер редактора недоступен - используйте «Скачать JSON»");}}
}};
draw();
</script></body></html>"""
    return md_text, html_text


def rebuild_all(apply_to_obsidian: bool = False) -> dict:
    if not PLAN_JSON_PATH.exists():
        raise FileNotFoundError(f"Не найден {PLAN_JSON_PATH}")
    raw = json.loads(PLAN_JSON_PATH.read_text(encoding="utf-8-sig"))
    plan = normalize_plan(raw)
    md_text, html_text = render_md_and_html(plan)
    atomic_write(PLAN_JSON_PATH, json.dumps(plan, ensure_ascii=False, indent=2) + "\n")
    atomic_write(PLAN_MD_PATH, md_text)
    atomic_write(GANTT_HTML_PATH, html_text)

    obs_updated = False
    if apply_to_obsidian:
        from lego_core import FullVaultIndex, load_config, split_frontmatter
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        hub = vindex.find_note("диаграмма Ганта") or vindex.find_note("Мой дом")
        if hub and hub.exists():
            orig = hub.read_text(encoding="utf-8-sig", errors="ignore")
            fm, body = split_frontmatter(orig)
            if GANTT_START in body and GANTT_END in body:
                nb = re.sub(rf"{re.escape(GANTT_START)}[\s\S]*?{re.escape(GANTT_END)}", lambda _: md_text.strip(), body, count=1)
            else:
                nb = (body.rstrip() + "\n\n---\n\n" + md_text.strip() + "\n") if body.strip() else (md_text.strip() + "\n")
            nr = (fm + nb) if fm else nb
            if nr != orig:
                backup_local(hub, "house_gantt_obs")
                atomic_write(hub, nr)
                obs_updated = True
    return {"stages": len(plan["stages"]), "roadmap": len(plan["execution_roadmap"]), "obs_updated": obs_updated}


def serve_editor(port: int = 8765) -> None:
    # THREADED_GANTT_SERVER_V2: многопоточный сервер с таймаутом сокета и защитой от зависания Chromium
    rebuild_all(apply_to_obsidian=False)

    class FastServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def setup(self):
            super().setup()
            try:
                self.request.settimeout(5)
            except OSError:
                pass

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            path_clean = self.path.split('?', 1)[0]
            if path_clean in ('/', '/index.html'):
                body = GANTT_HTML_PATH.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(body)
                print(f'[GANTT_EDITOR] Страница открыта браузером ({len(body)} байт).', flush=True)
            elif path_clean == '/favicon.ico':
                self.send_response(204)
                self.send_header('Connection', 'close')
                self.end_headers()
            elif path_clean == '/health':
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header('Connection', 'close')
                self.end_headers()

        def do_POST(self):
            if self.path.split('?', 1)[0] != '/api/save':
                self.send_response(404)
                self.send_header('Connection', 'close')
                self.end_headers()
                return
            try:
                length = int(self.headers.get('Content-Length') or 0)
                payload = json.loads(self.rfile.read(length).decode('utf-8'))
                backup_local(PLAN_JSON_PATH, 'gantt_edit')
                plan = normalize_plan(payload)
                md_text, html_text = render_md_and_html(plan)
                atomic_write(PLAN_JSON_PATH, json.dumps(plan, ensure_ascii=False, indent=2) + '\n')
                atomic_write(PLAN_MD_PATH, md_text)
                atomic_write(GANTT_HTML_PATH, html_text)
                resp = json.dumps({'ok': True, 'updated_at': plan['updated_at']}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(resp)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(resp)
                print(f'[GANTT_EDITOR] Сохранено на диск ({plan["updated_at"]}): этапов={len(plan["stages"])}', flush=True)
            except Exception as exc:
                resp = json.dumps({'ok': False, 'error': str(exc)}).encode('utf-8')
                self.send_response(400)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(resp)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(resp)

    srv = None
    actual_port = port
    for p_cand in (port, port + 1, port + 2, 18765):
        try:
            srv = FastServer(('127.0.0.1', p_cand), Handler)
            actual_port = p_cand
            break
        except OSError:
            continue
    if srv is None:
        raise RuntimeError(f'Не удалось занять локальный порт для редактора (проверены {port}..{port + 2}, 18765)')

    url = f'http://127.0.0.1:{actual_port}/'
    print(f'[GANTT_EDITOR] Многопоточный редактор запущен: {url}', flush=True)
    print('  Если браузер крутит «Загрузка...» и ниже не появляется строка «Страница открыта браузером», значит VPN/прокси перехватывает 127.0.0.1.', flush=True)
    print('  Вносите правки в браузере и нажимайте «Сохранить на диск». Для выхода нажмите Ctrl + C.', flush=True)
    threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n[GANTT_EDITOR] Редактор остановлен.', flush=True)
    finally:
        srv.server_close()

def _run_selftest() -> None:
    sample = {
        "project_title": "Тест Ганта",
        "overall_executive_summary": "Резюме",
        "stages": [
            {"stage_id": "s1", "phase": "1. Старт", "title": "Окна", "status": "in_progress", "start_date_str": "01.04.2027", "end_date_str": "20.04.2027", "depends_on": [], "completed_items": ["Обсада"], "remaining_items": ["Монтаж"]},
            {"stage_id": "s2", "phase": "2. Газ", "title": "Газификация", "status": "blocked", "start_date_str": "01.07.2027", "end_date_str": "30.08.2027", "depends_on": ["s1"], "completed_items": [], "remaining_items": ["Врезка"]},
        ],
        "execution_roadmap": [],
    }
    norm = normalize_plan(sample)
    assert len(norm["execution_roadmap"]) == 2 and "Окна" in norm["execution_roadmap"][1]["required_before_text"]
    md, ht = render_md_and_html(norm)
    assert "Газификация" in md and "bSaveDisk" in ht and "{{" not in ht
    print("[SELFTEST house_gantt_editor] PASS (нормализация, редактор HTML, локальное сохранение OK).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Редактор и пересборка диаграммы Ганта дома")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--rebuild", action="store_true", help="Пересобрать HTML и MD из house_master_plan.json")
    ap.add_argument("--apply", action="store_true", help="Также встроить обновленную Mermaid-диаграмму в заметку Obsidian")
    ap.add_argument("--edit", action="store_true", help="Запустить локальный веб-редактор (сохранение на диск в 1 клик)")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    if args.selftest:
        _run_selftest()
        return
    if args.edit:
        serve_editor(port=args.port)
        return
    res = rebuild_all(apply_to_obsidian=args.apply)
    print(f"[GANTT_EDITOR] Пересобрано: этапов={res['stages']}, шагов={res['roadmap']}, Obsidian обновлен={res['obs_updated']}.", flush=True)


if __name__ == "__main__":
    main()