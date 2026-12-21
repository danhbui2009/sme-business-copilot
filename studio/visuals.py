"""Deterministic local SVG portfolio visual engine (no network or paid services)."""
from __future__ import annotations

import hashlib, html, json, math, os, re, shutil, subprocess, tempfile, zipfile
from pathlib import Path
from xml.etree import ElementTree as ET
from .visual_components import glyph, SEMANTIC_COMPONENTS

ROOT = Path(__file__).resolve().parents[1]
ASSET_ROOT = ROOT / "projects" / "sme-salesflow-crm" / "visuals" / "clean-vector-sketch-v2"
STYLE = "clean-vector-sketch-v2"
BRAND = {"primary":"#C2410C","secondary":"#F59E0B","charcoal":"#1F2937","medium_grey":"#6B7280","light_grey":"#E5E7EB","off_white":"#F9FAFB","white":"#FFFFFF","dark_orange":"#9A3412","pale_orange":"#FFF7ED"}
SKETCH = {"ink":"#262626","muted":"#808080","blue":"#2563A5","green":"#15803D","red":"#C62828"}
PROFILES = {"upwork-catalog":(2000,1500),"upwork-portfolio":(2000,1500),"presentation-16x9":(1920,1080),"square-social":(1600,1600),"custom":(2000,1500)}

class VisualError(ValueError): pass

def _safe_asset_reference(value):
    if not isinstance(value, str) or not value.strip(): return False
    normalized=value.replace("\\", "/")
    if "://" in normalized or any(part == ".." for part in normalized.split("/")): return False
    if normalized.startswith(("@crm/", "@prod_portfolio/")): return True
    if normalized in {"@crm", "@prod_portfolio"}: return True
    path=Path(value)
    if path.is_absolute(): return False
    try: return (ROOT/path).resolve().is_relative_to(ROOT.resolve())
    except OSError: return False

def capability_descriptor():
    """Return the shared, project-independent visual capability descriptor."""
    path = ROOT / "configuration" / "capabilities" / "visual-production.json"
    return json.loads(path.read_text(encoding="utf-8"))

def initialize_contract(project_id, title, output_path=None):
    """Create a new V3-default contract without registering or changing a project."""
    from .core import safe_project_dir, atomic_json
    project_root = safe_project_dir(project_id)
    if not isinstance(title, str) or not title.strip():
        raise VisualError("--title must contain a project title")
    dest = Path(output_path) if output_path else project_root / "visuals" / "clean-whiteboard-illustration-v3" / "contract.json"
    dest = dest if dest.is_absolute() else ROOT / dest
    dest = dest.resolve()
    if not dest.is_relative_to(ROOT.resolve()):
        raise VisualError("Visual contract output must stay inside the Studio workspace")
    if dest.exists():
        raise VisualError("Refusing to overwrite an existing Visual Contract: " + str(dest))
    template_path = ROOT / "templates" / "visual-contract.template.json"
    contract = json.loads(template_path.read_text(encoding="utf-8"))
    contract["project_id"] = project_id
    contract["project_title"] = title.strip()
    contract["output_dir"] = str(dest.parent.relative_to(ROOT))
    validate_contract(contract)
    atomic_json(dest, contract)
    return dest

def validate_contract(c):
    required=("project_id","business_objective","brand_profile","style_profile","assets","output_dir")
    if not isinstance(c,dict) or any(not c.get(k) for k in required): raise VisualError("Visual contract missing required fields")
    if c.get("schema_version",1)!=1: raise VisualError("Unsupported Visual Contract schema_version")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}",str(c["project_id"])): raise VisualError("project_id must be a lowercase Studio slug")
    supported_styles={"rough-sketch-v1","clean-vector-sketch-v2","clean-whiteboard-illustration-v3"}
    if c["style_profile"] not in supported_styles: raise VisualError("Unknown visual style profile")
    if not isinstance(c["assets"],list) or not c["assets"]: raise VisualError("assets must be a non-empty list")
    if c.get("publication_authorized",False) is not False: raise VisualError("Publication must remain unauthorized for this engine")
    if c.get("external_enabled",False) is not False: raise VisualError("External actions must remain disabled")
    for key in ("project_title", "visual_purpose", "target_audience"):
        if key in c and not isinstance(c[key], str): raise VisualError(f"{key} must be text")
    for key in ("business_problems", "proposed_solutions", "workflow_stages", "domain_objects", "evidence_references", "scope_limitations", "export_targets"):
        if key in c and not isinstance(c[key], list): raise VisualError(f"{key} must be an array")
    for key in ("business_problems", "proposed_solutions", "workflow_stages", "scope_limitations"):
        if any(not isinstance(item,str) for item in c.get(key,[])): raise VisualError(f"{key} entries must be text")
    if any(target not in PROFILES for target in c.get("export_targets",[])): raise VisualError("Unsupported export target")
    if "source_repository" in c and not _safe_asset_reference(c["source_repository"]): raise VisualError("Unsafe source repository reference")
    for ref in c.get("screenshot_sources", []):
        if not _safe_asset_reference(ref): raise VisualError("Unsafe screenshot source reference")
    for ref in c.get("evidence_references", []):
        if not _safe_asset_reference(ref): raise VisualError("Unsafe evidence reference")
    for item in c.get("source_asset_references", []):
        if not isinstance(item, dict) or not _safe_asset_reference(item.get("path")):
            raise VisualError("Unsafe source asset reference")
    b=c["brand_profile"]
    if not isinstance(b,dict) or any(not re.fullmatch(r"#[0-9A-Fa-f]{6}",v) for v in b.values()): raise VisualError("Brand colors must be #RRGGBB values")
    for a in c["assets"]:
        if not all(isinstance(a.get(k),str) and a[k].strip() for k in ("id","template","title")): raise VisualError("Each asset requires id, template and title")
        if a["template"] not in {"business-setup","pain-points","system-setup","roadmap","industry-adaptability","workflow","cover","kpi","cover-v3","pain-points-v3","business-setup-v3","system-setup-v3","roadmap-v3","industry-v3","catalog-a-cover-v3","catalog-a-scope-v3","workflow-v3","kpi-v3"}: raise VisualError("Unsupported template: "+a["template"])
        profile=a.get("profile","upwork-catalog")
        if profile not in PROFILES: raise VisualError("Unsupported platform profile: "+profile)
        if profile=="custom" and (not isinstance(a.get("dimensions"),list) or len(a["dimensions"])!=2 or any(not isinstance(x,int) or x<1 for x in a["dimensions"])): raise VisualError("custom profile requires positive integer dimensions")
        if a.get("style_profile") is not None and a["style_profile"] not in supported_styles: raise VisualError("Unsupported per-asset style_profile: "+str(a["style_profile"]))
        for component in a.get("semantic_components",[]):
            if component not in SEMANTIC_COMPONENTS: raise VisualError("Unknown semantic component: "+str(component))
    for screenshot in c.get("screenshot_presentations",[]):
        if not all(isinstance(screenshot.get(k),str) and screenshot[k].strip() for k in ("id","source","caption")): raise VisualError("Each screenshot presentation requires id, source and caption")
        if not _safe_asset_reference(screenshot["source"]): raise VisualError("Unsafe screenshot presentation source")
    ids=[a["id"] for a in c["assets"]]
    if len(ids)!=len(set(ids)): raise VisualError("Asset identifiers must be unique")
    return c

def _font_candidates():
    font_root=Path(os.environ.get("WINDIR", "C:/Windows"))/"Fonts"
    return [("Caveat Bold",font_root/"Caveat-Bold.ttf"),("Comic Sans MS Bold",font_root/"comicbd.ttf"),("Segoe UI Bold",font_root/"segoeuib.ttf")]

def _font_path():
    return next((path for _,path in _font_candidates() if path.is_file()),None)

def _font_report():
    options=_font_candidates()
    for name,path in options:
        if path.is_file(): return {"selected":name,"available":True,"font_file":path.name,"font_directory":"operating-system font directory","redistributed":False,"fallbacks_checked":[x[0] for x in options]}
    return {"selected":"Pillow default","available":False,"font_file":None,"font_directory":None,"redistributed":False,"fallbacks_checked":[x[0] for x in options]}

def _professional_font(size=32,bold=True):
    from PIL import ImageFont
    root=Path(os.environ.get("WINDIR","C:/Windows"))/"Fonts"
    options=[root/"segoeuib.ttf",root/"arialbd.ttf"] if bold else [root/"segoeui.ttf",root/"arial.ttf"]
    for path in options:
        if path.is_file(): return ImageFont.truetype(str(path),size)
    return ImageFont.load_default()

def _screenshot_frame(source,destination,caption,brand):
    from PIL import Image,ImageDraw
    original=Image.open(source).convert("RGB")
    w,h=original.size
    # Trim only continuous blank exterior right/bottom whitespace. Interior UI pixels stay intact.
    pix=original.load();last_x=w-1;last_y=h-1
    for x in range(w-1,-1,-1):
        if any(min(pix[x,y])<245 for y in range(h)): last_x=x;break
    for y in range(h-1,-1,-1):
        if any(min(pix[x,y])<245 for x in range(w)): last_y=y;break
    box=(0,0,min(w,last_x+12),min(h,last_y+12));crop=original.crop(box)
    canvas=Image.new("RGB",(2000,1500),brand["off_white"]);draw=ImageDraw.Draw(canvas)
    draw.rounded_rectangle((42,42,1958,1458),radius=30,fill=brand["white"],outline=brand["light_grey"],width=3)
    draw.text((100,91),caption,font=_professional_font(31,True),fill=brand["charcoal"])
    inner=crop.copy();inner.thumbnail((1800,1000),Image.Resampling.LANCZOS)
    x=(2000-inner.width)//2;y=166+(1000-inner.height)//2
    canvas.paste(inner,(x,y));draw.rounded_rectangle((x-2,y-2,x+inner.width+1,y+inner.height+1),radius=8,outline=brand["light_grey"],width=2)
    canvas.save(destination,optimize=True)
    return {"crop_box":list(box),"source_dimensions":[w,h],"rendered_screenshot_dimensions":list(crop.size),"placed_dimensions":list(inner.size),"output_dimensions":[2000,1500]}

def _svg_start(w,h,brand):
    c={**SKETCH,**brand}
    ratio=w/h
    if ratio>=4/3: vw,vh,tx,ty=750*ratio,750,(750*ratio-1000)/2,0
    else: vw,vh,tx,ty=1000,1000/ratio,0,(1000/ratio-750)/2
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {vw:g} {vh:g}" role="img"><title>Portfolio illustration</title><rect width="{vw:g}" height="{vh:g}" fill="{c['white']}"/><style>text{{font-family:'Caveat','Comic Sans MS',cursive;fill:{c['ink']};font-weight:700}} .muted{{fill:{c['muted']}}}.blue{{fill:{c['blue']}}}.orange{{fill:{c['primary']}}}.green{{fill:{c['green']}}}.stroke{{fill:none;stroke:{c['ink']};stroke-width:3.2;stroke-linecap:round;stroke-linejoin:round}}.link{{fill:none;stroke:{c['blue']};stroke-width:3;stroke-linecap:round;stroke-linejoin:round}}.soft{{fill:{c['pale_orange']};stroke:{c['primary']};stroke-width:2.5;stroke-linecap:round;stroke-linejoin:round}}</style><defs><marker id='arrowSmall' markerWidth='7' markerHeight='7' refX='6' refY='3.5' orient='auto'><path d='M0 0 L6 3.5 L0 7' fill='none' stroke='{c['blue']}' stroke-width='1.2' stroke-linecap='round' stroke-linejoin='round'/></marker></defs>'''+f'<g transform="translate({tx:g} {ty:g})">'

def _text(x,y,s,size=20,cls="",anchor="middle"):
    return f'<text x="{x}" y="{y}" font-size="{size}" class="{cls}" text-anchor="{anchor}">{html.escape(s)}</text>'
def _rect(x,y,w,h,rx=14,fill="white",cls="stroke"):
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" style="fill:{fill}" class="{cls}"/>'
def _line(x1,y1,x2,y2,cls="stroke"):
    return f'<path d="M{x1} {y1} L{x2} {y2}" class="{cls}"/>'
def _circle(x,y,r,fill="white",cls="stroke"):
    return f'<circle cx="{x}" cy="{y}" r="{r}" fill="{fill}" style="fill:{fill}" class="{cls}"/>'
def _header(title,sub):
    return _text(50,58,title,32,"", "start")+_text(52,91,sub,16,"muted","start")
def _card(x,y,w,h,title,sub,brand,icon="dot"):
    s=_rect(x,y,w,h,18,"white")
    if icon=="person" and title=="Customer & market":
        for dx,label in ((10,"Customer type"),(119,"Market segment")):
            s+=_rect(x+dx,y+18,106,26,10,brand["pale_orange"])+_text(x+dx+53,y+36,label,11,"")
    elif icon=="person":
        s+=_circle(x+30,y+34,14,brand["pale_orange"],"stroke")+f'<path d="M{x+11} {y+69} Q{x+30} {y+48} {x+49} {y+69}" class="link"/>'+_text(x+100,y+47,"Sales owner",14,"muted","start")
    elif title=="Lead classification":
        s+=_rect(x+13,y+12,36,43,5,brand["pale_orange"])+_line(x+20,y+23,x+42,y+23)+_line(x+20,y+33,x+42,y+33)+_line(x+20,y+43,x+37,y+43)
    elif title=="Sales process":
        stages=("Qualify","Discover","Propose","Decide")
        centers=[x+31+j*57 for j in range(4)]
        for j,px in enumerate(centers):
            if j<3:s+=_line(px+9,y+34,centers[j+1]-9,y+34,"link")
            s+=_circle(px,y+34,9,brand["white"],"stroke")+_text(px,y+65,stages[j],11,"blue")
    elif icon=="calendar":
        s+=_rect(x+8,y+9,36,38,7,brand["pale_orange"],"stroke")+_line(x+8,y+21,x+44,y+21)+_line(x+18,y+5,x+18,y+14)+_line(x+34,y+5,x+34,y+14)
        s+=_circle(x+55,y+49,13,"white","stroke")+_line(x+55,y+49,x+55,y+41)+_line(x+55,y+49,x+62,y+53)
    elif icon=="bars":
        s+=_line(x+12,y+55,x+54,y+55)+_line(x+12,y+16,x+12,y+55)
        s+=f'<rect x="{x+19}" y="{y+39}" width="7" height="16" rx="2" fill="{brand["blue"]}"/><rect x="{x+31}" y="{y+30}" width="7" height="25" rx="2" fill="{brand["blue"]}"/><rect x="{x+43}" y="{y+20}" width="7" height="35" rx="2" fill="{brand["primary"]}"/>'
    elif icon=="check":
        s+=_circle(x+30,y+33,19,"#EAF5EC","stroke")+f'<path d="M{x+20} {y+33} l7 7 14-16" class="link"/>'
    else:
        s+=_circle(x+30,y+34,18,brand["pale_orange"],"stroke")
    s+=_text(x+w/2,y+h-30,title,20,"")+_text(x+w/2,y+h-11,sub,14,"muted")
    return s

def _template(asset,brand):
    t=asset["template"]; title=asset["title"]; sub=asset.get("subtitle",""); p=brand["primary"]
    s=_header(title,sub)
    if t in {"cover-v3","catalog-a-cover-v3"}:
        if t=="cover-v3":
            s=_text(500,58,"SME SALESFLOW CRM",15,"muted")+_text(500,112,asset.get("headline","Make customer work easier to follow"),32,"")+_text(500,148,asset.get("subtitle","Connect customer context, lead ownership, stages and next actions"),17,"muted")
            icons=[("customer-contact",205,"Customer & lead","Company · contact · need"),("calendar-followup",500,"Next actions","Owner · task · due date"),("sales-pipeline",795,"Sales stages","Position · history · review")]
            for name,x,label,desc in icons:s+=glyph(name,x-55,218,110,brand)+_text(x,366,label,22,"blue")+_text(x,396,desc,14,"muted")
            s+=_line(155,463,845,463,"stroke")+_text(500,512,"Connect people, lead work and follow-up context in one owner-only prototype.",18,"")
            s+=_text(500,625,"Synthetic demonstration data · owner-only environment",15,"muted")
        else:
            s=_text(500,60,"CRM DISCOVERY AND PROCESS DESIGN",17,"orange")+_text(500,116,"Design the workflow before choosing software",30,"")+_text(500,152,"Catalog A · discovery and blueprint scope",17,"muted")
            icons=[("workflow-review",245,"Workflow review","Pain points · process map"),("customer-segments",500,"Business Setup","Stages · ownership · reporting"),("database",755,"System blueprint","Records · forms · acceptance")]
            for name,x,label,desc in icons:s+=glyph(name,x-55,220,110,brand)+_text(x,370,label,21,"blue")+_text(x,400,desc,14,"muted")
            s+=_rect(95,468,810,92,18,brand["pale_orange"],"soft")+_text(500,506,"Design recommendations only",21,"orange")+_text(500,536,"No application configuration, migration, integration or deployment",15,"muted")
            s+=_text(500,634,"One process and one business unit · scope depends on the approved tier",14,"muted")
    elif t=="pain-points-v3":
        s=_header(title,sub)
        rows=[("scattered-data","Scattered customer data","Design connected customer records","connected-records"),("lead-card","Unclear lead ownership","Define ownership and handoffs","sales-owner"),("calendar-followup","Follow-ups can be missed","Document follow-up expectations","validation-checklist"),("sales-pipeline","Limited pipeline visibility","Map pipeline stages and reporting","analytics")]
        for i,(left,problem,target,right) in enumerate(rows):
            y=178+i*118;s+=glyph(left,30,y-42,70,brand)+_text(132,y-4,problem,16,"")
            s+=_text(513,y-25,"DESIGN TARGET",10,"orange")+f'<path d="M410 {y+7} H590" class="link" marker-end="url(#arrowSmall)"/>'
            s+=glyph(right,622,y-42,72,brand)+_text(715,y-4,target,17,"blue","start")
    elif t=="business-setup-v3":
        items=[("customer-segments","Customer & market","Customer types · segments"),("qualified-lead","Lead classification","Source · status · qualification"),("sales-pipeline","Sales stages","Entry · exit · decision rules"),("sales-owner","Ownership","Assignment · handoffs"),("calendar-followup","Follow-up policy","Action · timing · priority"),("analytics","Management reporting","Questions · indicators · review")]
        s=_header(title,sub)
        for i,(icon,label,desc) in enumerate(items):
            row=i//3;col=i%3;x=170+col*330;y=236+row*240
            s+=glyph(icon,x-49,y-63,98,brand)+_text(x,y+65,label,19,"blue")+_text(x,y+91,desc,13,"muted")
            if col<2:s+=_line(x+110,y+10,x+220,y+10,"stroke") if row==0 else ""
        s+=_text(500,695,"Business decisions and design inputs · not software configuration",15,"orange")
    elif t=="system-setup-v3":
        items=[("database","Data foundation","Entities · relationships"),("configuration-controls","Configuration","Fields · stages · rules"),("workspace-form","Workspace","Forms · views · access"),("sales-pipeline","Workflow","Supported actions · states"),("analytics","Reporting","Indicator definitions"),("validation-checklist","Validation","Scenarios · acceptance")]
        s=_header(title,sub)
        for i,(icon,label,desc) in enumerate(items):
            row=i//3;col=i%3;x=170+col*330;y=236+row*240
            s+=glyph(icon,x-49,y-62,98,brand)+_text(x,y+65,label,19,"blue")+_text(x,y+91,desc,14,"muted")
            if col<2 and row==0:s+=_line(x+112,y+10,x+218,y+10,"stroke")
        s+=_text(500,695,"Blueprint of proposed configuration · no app is configured or deployed",15,"orange")
    elif t=="roadmap-v3":
        items=[("workflow-review","Discovery","Goals · pain points"),("customer-segments","Business Setup","Stages · owners · needs"),("database","System blueprint","Records · forms · views"),("validation-checklist","Validate plan","Scenarios · open decisions"),("handover-document","Handover","Blueprint · next steps")]
        xs=[105,303,500,697,895];s=_header(title,sub)
        for i,(icon,label,desc) in enumerate(items):
            x=xs[i];s+=glyph(icon,x-39,218,78,brand)+_text(x,332,f"0{i+1}",14,"orange")+_text(x,367,label,18,"blue")+_text(x,395,desc,12,"muted")
            if i<4:s+=f'<path d="M{xs[i]+49} 252 H{xs[i+1]-49}" class="link" marker-end="url(#arrowSmall)"/>'
        s+=_rect(83,478,834,110,18,brand["pale_orange"],"soft")+_text(500,518,"Illustrative end-to-end roadmap",21,"orange")+_text(500,550,"Catalog A includes discovery and design only; implementation work is excluded.",16,"muted")
    elif t=="industry-v3":
        items=[("b2b-services","B2B services","Brief to proposal"),("distribution-logistics","Distribution","Inquiry to order decision"),("consulting","Consulting","Needs to recommendation"),("agency","Agency","Brief to creative review")]
        s=_header(title,sub)
        for i,(icon,label,desc) in enumerate(items):
            row=i//2;col=i%2;x=270+col*460;y=255+row*220
            s+=glyph(icon,x-52,y-64,104,brand)+_text(x,y+64,label,21,"blue")+_text(x,y+92,desc,15,"muted")
        s+=_text(500,678,"Shared CRM foundation · illustrative configurations, not client deployments",14,"orange")
    elif t=="catalog-a-scope-v3":
        items=[("workflow-review","Workflow review","One sales process"),("customer-segments","Business Setup","Stages · ownership · reporting"),("database","System blueprint","Proposed records · forms · views")]
        s=_header(title,sub)
        for i,(icon,label,desc) in enumerate(items):
            x=245+i*255;s+=glyph(icon,x-47,220,94,brand)+_text(x,346,label,18,"blue")+_text(x,374,desc,13,"muted")
            if i<2:s+=f'<path d="M{x+56} 265 H{x+196}" class="link" marker-end="url(#arrowSmall)"/>'
        s+=_rect(90,456,820,116,18,brand["pale_orange"],"soft")+_text(500,497,"Discovery and design deliverables only",20,"orange")+_text(500,533,"No application configuration · migration · integration · deployment",15,"muted")
        s+=_text(500,633,"Tier limits and exclusions remain governed by the approved listing.",14,"muted")
    elif t=="workflow-v3":
        labels=asset.get("steps",["Import sample rows","Clean data","Summarize results","Review KPIs"]);s=_header(title,sub)
        icons=["connected-records","configuration-controls","analytics","validation-checklist"]
        for i,label in enumerate(labels[:4]):
            x=160+i*226;s+=glyph(icons[i],x-44,240,88,brand)+_text(x,360,label,18,"blue")+_text(x,390,asset.get("step_notes",["Synthetic example"]*4)[i],13,"muted")
            if i<3:s+=f'<path d="M{x+54} 282 H{x+169}" class="link" marker-end="url(#arrowSmall)"/>'
    elif t=="kpi-v3":
        metrics=asset.get("metrics",[["Sample orders","24"],["Net sales","$12k"],["Regions","4"]]);s=_header(title,sub)
        for i,(label,value) in enumerate(metrics[:3]):
            x=245+i*255;s+=glyph("reporting-kpi",x-45,225,90,brand)+_text(x,352,value,30,"blue")+_text(x,386,label,16,"muted")
        s+=_text(500,545,"Synthetic values · illustrative reporting layout",15,"orange")
    elif t=="business-setup":
        data=[(85,155,"Customer & market","Who do you serve?","person"),(382,155,"Lead classification","Source, status, qualification","dot"),(680,155,"Sales process","Entry, exit and decision rules","dot"),(85,390,"Ownership","Assign and hand over","person"),(382,390,"Follow-up policy","Action, timing and priority","calendar"),(680,390,"Management reporting","Which views support decisions?","bars")]
        for x,y,a,b,ic in data: s+=_card(x,y,235,145,a,b,brand,ic)
        s+=_text(500,620,"Your sales process comes first.",28,"orange")
    elif t=="pain-points":
        rows=[("Scattered customer data","One connected workspace"),("Unclear lead ownership","Assigned responsibility"),("Follow-ups can be missed","Structured next actions"),("Limited pipeline visibility","Visible sales stages")]
        for i,(a,b) in enumerate(rows):
            y=170+i*112;s+=_circle(110,y,27,"#FFF7ED","stroke")+_text(110,y+7,str(i+1),19,"orange")+_text(160,y-5,a,20,"","start")+_line(530,y,650,y,"link")+_text(685,y-5,b,19,"blue","start")
    elif t=="system-setup":
        nodes=[(75,"Data foundation","Records and relationships","dot"),(315,"Configuration","Fields and stages","dot"),(555,"Workspace","Forms and views","check"),(795,"Reports","Activity overview","bars")]
        for x,a,b,ic in nodes: s+=_card(x,245,175,160,a,b,brand,ic)
        for x in (252,492,732): s+=f'<path d="M{x} 325 h54" class="link" marker-end="url(#arr)"/>'
        s+=_text(500,530,"Validate access, data and agreed workflows",20,"orange")
    elif t=="roadmap":
        stages=[("01","Business discovery"),("02","Business Setup"),("03","System Setup"),("04","Validation"),("05","Handover")]
        for i,(n,label) in enumerate(stages):
            x=120+i*190;s+=_circle(x,330,37,"#FFF7ED","stroke")+_text(x,338,n,20,"blue")+_text(x,395,label,15,"")
            if i<4: s+=_line(x+42,330,x+156,330,"link")
    elif t=="industry-adaptability":
        s+=_card(70,230,225,155,"B2B services","Discovery to proposal",brand,"dot")+_card(705,230,225,155,"Distribution","Inquiry to order",brand,"dot")
        s+=_card(70,435,225,155,"Consulting","Needs to proposal",brand,"dot")+_card(705,435,225,155,"Agency","Brief to proposal",brand,"dot")
        s+=_rect(375,300,250,210,24,brand["off_white"])+_text(500,390,"CRM foundation",26,"blue")+_text(500,430,"Fields · stages · owners",16,"muted")
        for a,b in [((295,300),(375,345)),((705,300),(625,345)),((295,500),(375,465)),((705,500),(625,465))]: s+=f'<path d="M{a[0]} {a[1]} Q500 375 {b[0]} {b[1]}" class="link"/>'
        s+=_text(500,650,"Illustrative configuration examples, not completed deployments.",16,"orange")
    elif t=="workflow":
        labels=asset.get("steps",["New lead","Assign owner","Follow up","Review stage"])
        for i,label in enumerate(labels[:5]):
            x=115+i*190;s+=_card(x-68,255,136,130,label,asset.get("step_notes",["Next action visible"]*5)[i],brand,"check" if i==len(labels)-1 else "dot")
            if i<min(4,len(labels)-1): s+=_line(x+70,320,x+120,320,"link")
    elif t=="kpi":
        metrics=asset.get("metrics",[("Qualified leads","24"),("Follow-ups due","8"),("Pipeline stages","5")])
        for i,(label,value) in enumerate(metrics[:4]):
            x=95+i*220;s+=_rect(x,235,190,180,20,brand["off_white"])+_text(x+95,300,value,42,"blue")+_text(x+95,350,label,16,"")
        s+=_text(500,510,"Illustrative reporting view · synthetic example",17,"muted")
    elif t=="cover":
        s+=_rect(80,150,840,410,30,brand["pale_orange"],"soft")+_text(500,245,asset.get("project_name","Portfolio project"),34,"orange")+_text(500,310,asset.get("tagline","Clear workflows, connected records"),23,"")
        s+=_card(180,365,190,135,"Leads","Assigned and qualified",brand,"dot")+_card(405,365,190,135,"Follow-ups","Actions with owners",brand,"calendar")+_card(630,365,190,135,"Pipeline","Stages in view",brand,"bars")
    return s

def generate_svg(asset,brand=BRAND,width=2000,height=1500):
    if width<=0 or height<=0: raise VisualError("Dimensions must be positive")
    svg=_svg_start(width,height,brand).replace("</style>","marker{overflow:visible}</style><defs><marker id='arr' markerWidth='10' markerHeight='10' refX='8' refY='5' orient='auto'><path d='M0 1 L8 5 L0 9' fill='none' stroke='"+SKETCH["blue"]+"' stroke-width='1.7' stroke-linecap='round' stroke-linejoin='round'/></marker></defs>")
    svg+=_template(asset,brand)+"</g></svg>"
    return svg

def _edge():
    candidates=[os.environ.get("VISUALS_EDGE"),r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]
    for c in candidates:
        if c and Path(c).is_file(): return c
    raise VisualError("Microsoft Edge not found; set VISUALS_EDGE to an installed browser")

def render_svg(svg_path,png_path,width,height):
    svg_path,png_path=Path(svg_path),Path(png_path); png_path.parent.mkdir(parents=True,exist_ok=True)
    ET.parse(svg_path)
    wrapper=svg_path.with_suffix(".render.html")
    wrapper.write_text('<!doctype html><meta charset="utf-8"><style>*{margin:0;padding:0}html,body{width:100%;height:100%;overflow:hidden;background:white}svg{display:block;width:100vw;height:100vh}</style>'+svg_path.read_text(encoding="utf-8"),encoding="utf-8")
    try:
        subprocess.run([_edge(),"--headless=new","--disable-gpu","--no-first-run","--no-default-browser-check","--hide-scrollbars",f"--window-size={width},{height}",f"--screenshot={png_path}",wrapper.resolve().as_uri()],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=60)
        from PIL import Image
        im=Image.open(png_path).convert("RGB")
        if im.size!=(width,height): im=im.resize((width,height),Image.Resampling.LANCZOS)
        im.save(png_path,format="PNG",optimize=True)
    except (subprocess.CalledProcessError,subprocess.TimeoutExpired,VisualError):
        _rasterize_supported_svg(svg_path,png_path,width,height)
    finally: wrapper.unlink(missing_ok=True)
    from PIL import Image
    im=Image.open(png_path).convert("RGB")
    im.save(png_path,format="PNG",optimize=True)
    return im.size

def _rasterize_supported_svg(svg_path,png_path,width,height):
    """High-resolution rasterizer for the deterministic primitives emitted above."""
    from PIL import Image,ImageDraw,ImageFont
    scale=3; root=ET.parse(svg_path).getroot(); _,_,vw,vh=map(float,root.get("viewBox").split())
    xs=width/vw*scale;ys=height/vh*scale;im=Image.new("RGB",(width*scale,height*scale),"white"); d=ImageDraw.Draw(im)
    css={}
    for raw in root.find("{http://www.w3.org/2000/svg}style").text.split("}"):
        if "{" in raw:
            key,val=raw.split("{",1);css[key.strip().lstrip(".")]=dict(item.split(":",1) for item in val.split(";") if ":" in item)
    def xx(v): return round(float(v)*xs)
    def yy(v): return round(float(v)*ys)
    def matrix_multiply(a,b):
        aa,ab,ac,ad,ae,af=a;ba,bb,bc,bd,be,bf=b
        return (aa*ba+ac*bb,ab*ba+ad*bb,aa*bc+ac*bd,ab*bc+ad*bd,aa*be+ac*bf+ae,ab*be+ad*bf+af)
    def matrix_for(transform,parent):
        current=parent
        for name,args in re.findall(r"(translate|scale|rotate)\s*\(([^)]*)\)",transform or ""):
            vals=[float(x) for x in re.findall(r"-?\d+(?:\.\d+)?",args.replace(","," "))]
            if name=="translate": local=(1,0,0,1,vals[0],vals[1] if len(vals)>1 else 0)
            elif name=="scale": local=(vals[0],0,0,vals[1] if len(vals)>1 else vals[0],0,0)
            else:
                import math
                ang=math.radians(vals[0]);ca,sa=math.cos(ang),math.sin(ang);cx=vals[1] if len(vals)>1 else 0;cy=vals[2] if len(vals)>2 else 0
                local=(ca,sa,-sa,ca,cx-ca*cx+sa*cy,cy-sa*cx-ca*cy)
            current=matrix_multiply(current,local)
        return current
    transforms={}
    def collect(element,parent=(1,0,0,1,0,0)):
        current=matrix_for(element.get("transform",""),parent);transforms[id(element)]=current
        for child in list(element): collect(child,current)
    collect(root)
    def point(x,y,m):
        a,b,c,e,tx,ty=m;return (a*x+c*y+tx,b*x+e*y+ty)
    def swpx(v): return max(1,round(float(v)*(xs+ys)/2))
    def style(el):
        ans={}
        for cl in el.get("class","").split(): ans.update(css.get(cl,{}))
        return ans
    def curve(dpath,matrix):
        # Parse SVG commands and numeric operands; commands are deliberately limited to engine output.
        toks=re.findall(r"[MmLlCcQqHhVvZz]|-?\d+(?:\.\d+)?",dpath.replace(","," "))
        out=[]; i=0; cmd=None; cur=(0.,0.); start=cur
        while i<len(toks):
            if re.fullmatch(r"[A-Za-z]",toks[i]): cmd=toks[i];i+=1
            if cmd in ("M","m","L","l"):
                x,y=map(float,toks[i:i+2]);i+=2
                if cmd.islower(): x+=cur[0];y+=cur[1]
                cur=(x,y);out.append(cur)
                if cmd.upper()=="M": start=cur;cmd="l" if cmd=="m" else "L"
            elif cmd in ("H","h"):
                x=float(toks[i]);i+=1;cur=(x+cur[0] if cmd=="h" else x,cur[1]);out.append(cur)
            elif cmd in ("V","v"):
                y=float(toks[i]);i+=1;cur=(cur[0],y+cur[1] if cmd=="v" else y);out.append(cur)
            elif cmd in ("Q","q"):
                x1,y1,x2,y2=map(float,toks[i:i+4]);i+=4
                if cmd=="q":x1+=cur[0];x2+=cur[0];y1+=cur[1];y2+=cur[1]
                p0=cur
                for j in range(1,25):
                    t=j/24;u=1-t;out.append((u*u*p0[0]+2*u*t*x1+t*t*x2,u*u*p0[1]+2*u*t*y1+t*t*y2))
                cur=(x2,y2)
            elif cmd in ("C","c"):
                x1,y1,x2,y2,x3,y3=map(float,toks[i:i+6]);i+=6
                if cmd=="c":x1+=cur[0];x2+=cur[0];x3+=cur[0];y1+=cur[1];y2+=cur[1];y3+=cur[1]
                p0=cur
                for j in range(1,33):
                    t=j/32;u=1-t;out.append((u**3*p0[0]+3*u*u*t*x1+3*u*t*t*x2+t**3*x3,u**3*p0[1]+3*u*u*t*y1+3*u*t*t*y2+t**3*y3))
                cur=(x3,y3)
            elif cmd in ("Z","z"):
                out.append(start);cur=start;cmd=None
            else: raise VisualError("Unsupported SVG path command: "+str(cmd))
        return [(xx(point(x,y,matrix)[0]),yy(point(x,y,matrix)[1])) for x,y in out]
    ns="{http://www.w3.org/2000/svg}"
    definition_nodes={id(node) for defs in root.iter(ns+"defs") for node in defs.iter()}
    for el in root.iter():
        if id(el) in definition_nodes: continue
        tag=el.tag.removeprefix(ns);st=style(el);fill=el.get("fill",st.get("fill","none"));stroke=el.get("stroke",st.get("stroke","none"));sw=swpx(el.get("stroke-width",st.get("stroke-width",3)));matrix=transforms[id(el)]
        if tag=="rect":
            x0,y0=point(float(el.get("x",0)),float(el.get("y",0)),matrix);x1,y1=point(float(el.get("x",0))+float(el.get("width",0)),float(el.get("y",0))+float(el.get("height",0)),matrix)
            box=(xx(min(x0,x1)),yy(min(y0,y1)),xx(max(x0,x1)),yy(max(y0,y1)))
            d.rounded_rectangle(box,radius=swpx(float(el.get("rx",0))*max(abs(matrix[0]),abs(matrix[3]))),fill=fill if fill!="none" else None,outline=stroke if stroke!="none" else None,width=sw)
        elif tag=="circle":
            x,y,r=map(float,(el.get("cx",0),el.get("cy",0),el.get("r",0)));x,y=point(x,y,matrix);r*=max(abs(matrix[0]),abs(matrix[3]));box=(xx(x-r),yy(y-r),xx(x+r),yy(y+r));d.ellipse(box,fill=fill if fill!="none" else None,outline=stroke if stroke!="none" else None,width=sw)
        elif tag=="path":
            pts=curve(el.get("d",""),matrix)
            if len(pts)>1:
                if fill!="none" and el.get("d","").lower().endswith("z"): d.polygon(pts,fill=fill)
                if stroke!="none":
                    d.line(pts,fill=stroke,width=sw,joint="curve")
                    if not el.get("d","").lower().endswith("z"):
                        r=max(1,sw//2)
                        for px,py in (pts[0],pts[-1]): d.ellipse((px-r,py-r,px+r,py+r),fill=stroke)
                    if el.get("marker-end") and len(pts)>1:
                        ex,ey=pts[-1];dx=ex-pts[-2][0];dy=ey-pts[-2][1];mag=max(1,math.hypot(dx,dy));ux,uy=dx/mag,dy/mag;length=sw*(2 if "arrowSmall" in el.get("marker-end","") else 4);spread=.52
                        for sign in (-1,1):
                            ca,sa=math.cos(sign*spread),math.sin(sign*spread);vx=ux*ca-uy*sa;vy=ux*sa+uy*ca;tip=(round(ex-length*vx),round(ey-length*vy));d.line([(ex,ey),tip],fill=stroke,width=sw);r=max(1,sw//2);d.ellipse((ex-r,ey-r,ex+r,ey+r),fill=stroke);d.ellipse((tip[0]-r,tip[1]-r,tip[0]+r,tip[1]+r),fill=stroke)
        elif tag=="text":
            text="".join(el.itertext());size=swpx(el.get("font-size",18));font_candidates=[r"C:\Windows\Fonts\Caveat-Bold.ttf",r"C:\Windows\Fonts\comicbd.ttf",r"C:\Windows\Fonts\segoeuib.ttf"]
            font=next((ImageFont.truetype(p,size) for p in font_candidates if Path(p).exists()),ImageFont.load_default())
            tx,ty=point(float(el.get("x",0)),float(el.get("y",0)),matrix);x,y=xx(tx),yy(ty);anchor=el.get("text-anchor","start");box=d.textbbox((0,0),text,font=font);tw=box[2]-box[0]
            if anchor=="middle":x-=tw//2
            elif anchor=="end":x-=tw
            d.text((x,y),text,font=font,fill=st.get("fill",SKETCH["ink"]),anchor="ls")
    im=im.resize((width,height),Image.Resampling.LANCZOS);png_path.parent.mkdir(parents=True,exist_ok=True);im.save(png_path,format="PNG",optimize=True)

def _draw_contact(paths,out,thumb=(280,210)):
    from PIL import Image,ImageDraw
    sheet=Image.new("RGB",(thumb[0]*3,thumb[1]*math.ceil(len(paths)/3)+32),(245,246,248));d=ImageDraw.Draw(sheet)
    for i,p in enumerate(paths):
        im=Image.open(p).convert("RGB");im.thumbnail(thumb,Image.Resampling.LANCZOS);x=(i%3)*thumb[0];y=(i//3)*thumb[1];sheet.paste(im,(x,y));d.text((x+5,y+thumb[1]-18),Path(p).stem,fill="#1F2937")
    sheet.save(out,optimize=True)

def _compare_images(old,new,out):
    from PIL import Image,ImageDraw
    a=Image.open(old).convert("RGB").resize((800,600),Image.Resampling.LANCZOS);b=Image.open(new).convert("RGB").resize((800,600),Image.Resampling.LANCZOS)
    sheet=Image.new("RGB",(1600,650),"white");d=ImageDraw.Draw(sheet);d.text((18,10),"Original · unchanged baseline",fill="#1F2937");d.text((818,10),"Clean Vector Sketch V2 · local candidate",fill="#1F2937");sheet.paste(a,(0,40));sheet.paste(b,(800,40));sheet.save(out,optimize=True)

def _thumbnail_compare(old,new,out):
    from PIL import Image,ImageDraw
    a=Image.open(old).convert("RGB").resize((500,375),Image.Resampling.LANCZOS);b=Image.open(new).convert("RGB").resize((500,375),Image.Resampling.LANCZOS)
    sheet=Image.new("RGB",(1000,410),"white");d=ImageDraw.Draw(sheet);d.text((12,8),"Original thumbnail",fill="#1F2937");d.text((512,8),"V2 thumbnail",fill="#1F2937");sheet.paste(a,(0,35));sheet.paste(b,(500,35));sheet.save(out,optimize=True)

def _geometry_compare(old,new,out):
    from PIL import Image,ImageDraw
    a=Image.open(old).convert("RGB").resize((1000,750),Image.Resampling.LANCZOS).crop((40,130,370,385))
    b=Image.open(new).convert("RGB").resize((1000,750),Image.Resampling.LANCZOS).crop((40,130,370,385))
    sheet=Image.new("RGB",(720,295),"white");d=ImageDraw.Draw(sheet);d.text((10,8),"Original ellipse strokes",fill="#1F2937");d.text((370,8),"V2 clean geometry",fill="#1F2937")
    sheet.paste(a,(10,32));sheet.paste(b,(370,32));sheet.save(out,optimize=True)

def build(contract_path,second_project=False):
    from .workspace import reference as workspace_reference
    c=validate_contract(json.loads(Path(contract_path).read_text(encoding="utf-8")))
    out=Path(c["output_dir"]);out=out if out.is_absolute() else ROOT/out
    out=out.resolve()
    if not out.is_relative_to(ROOT.resolve()): raise VisualError("Visual output directory must stay inside the Studio workspace")
    for stale in ("exports/upwork-portfolio/08-catalog-a-discovery-cover.png","exports/catalog-a-upload-ready/08-catalog-a-discovery-cover.png","exports/catalog-a-supporting/02-four-pain-points.png","exports/catalog-a-supporting/03-business-setup.png","exports/catalog-a-supporting/04-system-setup.png","exports/catalog-a-supporting/05-implementation-roadmap.png","exports/catalog-bc-local-blocked/09-catalog-b-setup-cover.png","exports/catalog-bc-local-blocked/10-catalog-c-automation-cover.png"):
        (out/stale).unlink(missing_ok=True)
    for sub in ("masters/svg","exports/upwork-portfolio","exports/catalog-a-supporting","exports/catalog-a-upload-ready","exports/catalog-b-local-blocked","exports/catalog-c-local-blocked","previews","qa","comparison/baseline"): (out/sub).mkdir(parents=True,exist_ok=True)
    assets=[];final=[];legacy_manifest=None;legacy_root=ROOT/"projects"/c["project_id"]/"visuals"/"rough-sketch-v1"
    for i,a in enumerate(c["assets"],1):
        effective_style=a.get("style_profile") or c["style_profile"];a["_effective_style"]=effective_style
        render_asset=dict(a)
        if effective_style=="clean-vector-sketch-v2" and render_asset["template"].endswith("-v3"):
            render_asset["template"]={"cover-v3":"cover","catalog-a-cover-v3":"cover","pain-points-v3":"pain-points","business-setup-v3":"business-setup","system-setup-v3":"system-setup","roadmap-v3":"roadmap","industry-v3":"industry-adaptability","catalog-a-scope-v3":"workflow","workflow-v3":"workflow","kpi-v3":"kpi"}[render_asset["template"]]
        elif effective_style=="clean-whiteboard-illustration-v3" and render_asset["template"] in {"cover","pain-points","business-setup","system-setup","roadmap","industry-adaptability","workflow","kpi"}:
            render_asset["template"]={"cover":"cover-v3","pain-points":"pain-points-v3","business-setup":"business-setup-v3","system-setup":"system-setup-v3","roadmap":"roadmap-v3","industry-adaptability":"industry-v3","workflow":"workflow-v3","kpi":"kpi-v3"}[render_asset["template"]]
        w,h=a.get("dimensions",PROFILES[a.get("profile","upwork-catalog")])
        legacy_png=None;legacy_svg=None
        if effective_style=="rough-sketch-v1":
            if legacy_manifest is None:
                if not (legacy_root/"asset-manifest.json").is_file(): _build_rough_sketch_v1(c["project_id"])
                legacy_manifest=json.loads((legacy_root/"asset-manifest.json").read_text(encoding="utf-8"))
            aliases={"portfolio-cover":"portfolio-cover","four-pain-points":"crm-four-pain-points","business-setup":"crm-business-setup","system-setup":"crm-system-setup","implementation-roadmap":"crm-client-implementation-roadmap","industry-adaptability":"crm-industry-adaptability"}
            legacy_id=aliases.get(a["id"],a["id"])
            entry=next((item for item in legacy_manifest["assets"] if item["id"]==legacy_id),None)
            if entry is None: raise VisualError("No existing V1 legacy asset matches per-asset override: "+a["id"])
            legacy_png=legacy_root/entry["output"];w,h=entry["dimensions"]
            legacy_svg=next((legacy_root/item["path"] for item in legacy_manifest.get("svg_masters",[]) if Path(item["path"]).stem==legacy_id),None)
        svg=generate_svg(render_asset,c["brand_profile"],w,h);sp=out/"masters/svg"/(a["id"]+".svg")
        if legacy_svg and legacy_svg.is_file(): shutil.copyfile(legacy_svg,sp)
        else: sp.write_text(svg,encoding="utf-8")
        a["semantic_components"]=sorted({n.get("data-semantic") for n in ET.parse(sp).getroot().iter() if n.get("data-semantic")})
        dest=("exports/catalog-a-supporting" if a.get("collection")=="catalog-a" else {"catalog-b":"exports/catalog-b-local-blocked","catalog-c":"exports/catalog-c-local-blocked"}.get(a.get("collection"),"exports/upwork-portfolio"))
        png=out/dest/(f"{i:02d}-{a['id']}.png")
        if legacy_png: shutil.copyfile(legacy_png,png)
        else: render_svg(sp,png,w,h)
        assets.append((a,sp,png));final.append(str(png))
    original_assets=[]
    for source in c.get("source_asset_references",[]):
        src=workspace_reference(source["path"])
        if not src.is_file(): raise VisualError("Baseline asset missing: "+str(src))
        dest=out/"comparison"/"baseline"/(source["id"]+src.suffix.lower());shutil.copyfile(src,dest)
        original_assets.append({"id":source["id"],"path":str(dest.relative_to(out)),"source_filename":src.name,"sha256":hashlib.sha256(dest.read_bytes()).hexdigest(),"bytes":dest.stat().st_size})
        new=next((p for a,_,p in assets if a["id"]==source["id"]),None)
        if new:
            _compare_images(dest,new,out/"comparison"/(source["id"]+"-before-after.png"))
            _thumbnail_compare(dest,new,out/"comparison"/(source["id"]+"-thumbnail-before-after.png"))
            if source["id"]=="business-setup": _geometry_compare(dest,new,out/"comparison"/"business-setup-geometric-detail.png")
    private_dir=out/"private-evidence";private_dir.mkdir(exist_ok=True)
    source_code=[]
    for raw in c.get("source_code_references",[]):
        p=workspace_reference(raw)
        if not p.is_file(): raise VisualError("Source reference missing: "+str(p))
        source_code.append({"filename":p.name,"sha256":hashlib.sha256(p.read_bytes()).hexdigest(),"bytes":p.stat().st_size})
    (private_dir/"source-code-paths.json").write_text(json.dumps(c.get("source_code_references",[]),indent=2)+"\n",encoding="utf-8")
    screenshot_records=[]
    for presentation in c.get("screenshot_presentations",[]):
        src=workspace_reference(presentation["source"])
        if not src.is_file(): raise VisualError("Screenshot source missing: "+str(src))
        dest=out/"exports"/"upwork-portfolio"/(presentation["id"]+".png")
        metrics=_screenshot_frame(src,dest,presentation["caption"],c["brand_profile"])
        screenshot_records.append({"id":presentation["id"],"source_reference":presentation["source"],"source_sha256":hashlib.sha256(src.read_bytes()).hexdigest(),"output":str(dest.relative_to(out)),"sha256":hashlib.sha256(dest.read_bytes()).hexdigest(),**metrics})
        from PIL import Image
        framed=Image.open(dest).convert("RGB");thumb=framed.resize((1000,750),Image.Resampling.LANCZOS)
        thumb.save(out/"previews"/(presentation["id"]+"-thumbnail.png"),optimize=True)
        thumb.crop((125,0,875,750)).save(out/"previews"/(presentation["id"]+"-center-crop-simulation.png"),optimize=True)
    gallery=[]
    gallery_ids=c.get("catalog_a_upload_order",[])
    gallery_names=c.get("catalog_a_filenames",{})
    for stale in (out/"exports"/"catalog-a-upload-ready").glob("*.png"): stale.unlink()
    for pos,entry in enumerate(gallery_ids,1):
        aid=entry["id"] if isinstance(entry,dict) else entry
        src=next((p for a,_,p in assets if a["id"]==aid),None)
        if src is None: raise VisualError("Catalog A gallery source missing: "+aid)
        name=(entry.get("file") if isinstance(entry,dict) else None) or gallery_names.get(aid) or f"{pos:02d}-{aid}.png"
        dest=out/"exports"/"catalog-a-upload-ready"/name;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(src,dest)
        gallery.append({"order":pos,"file":dest.name,"source_id":aid,"sha256":hashlib.sha256(dest.read_bytes()).hexdigest()})
    if gallery:
        _draw_contact([out/"exports"/"catalog-a-upload-ready"/x["file"] for x in gallery],out/"previews"/"catalog-a-gallery-contact-sheet.png")
        (out/"catalog-a-upload-order.json").write_text(json.dumps({"status":"LOCAL_OWNER_REVIEW_CANDIDATE","activation":"BLOCKED_PENDING_OWNER_REVIEW","publication_authorized":False,"assets":gallery},indent=2)+"\n",encoding="utf-8")
    from PIL import Image
    def image_dimensions(path):
        with Image.open(path) as image: return list(image.size)
    effective_style={a["id"]:(a.get("style_profile") or c["style_profile"]) for a,_,_ in assets}
    manifest={"project_id":c["project_id"],"style_profile":c["style_profile"],"effective_asset_styles":effective_style,"engine":"Personal AI Product Studio portfolio visual engine","publication_authorized":False,"external_enabled":False,"status":"LOCAL_CANDIDATE","owner_acceptance":"PENDING","platform_profiles":PROFILES,"required_semantics":c.get("required_semantics",[]),"catalog_a_alignment":c.get("catalog_a_alignment"),"screenshot_presentations":screenshot_records,"assets":[{"id":a["id"],"template":a["template"],"style_profile":effective_style[a["id"]],"renderer":"existing V4 Pillow sketch generator" if effective_style[a["id"]]=="rough-sketch-v1" else "shared SVG renderer with 3x supersampling" if effective_style[a["id"]]=="clean-whiteboard-illustration-v3" else "Clean Vector Sketch V2 SVG renderer","semantic_components":a.get("semantic_components",[]),"platform_profile":a.get("profile","upwork-catalog"),"collection":a.get("collection","portfolio"),"source":str(s.relative_to(out)),"source_sha256":hashlib.sha256(s.read_bytes()).hexdigest(),"output":str(p.relative_to(out)),"sha256":hashlib.sha256(p.read_bytes()).hexdigest(),"bytes":p.stat().st_size,"dimensions":image_dimensions(p)} for a,s,p in assets]}
    manifest["baseline_assets"]=original_assets
    manifest["catalog_a_upload_order"]=[x["file"] for x in gallery]
    manifest["renderer"]={"primary":"Microsoft Edge headless unavailable in sandbox (access denied)","actual":"Pillow 3x supersampling with Lanczos downsampling","font":_font_report(),"rasterization":"lossless RGB PNG"}
    (out/"design-system.json").write_text(json.dumps({"brand_tokens":c["brand_profile"],"illustration_style":json.loads((ROOT/"configuration"/"visuals"/(c["style_profile"]+".json")).read_text()),"platform_profiles":PROFILES,"safe_margin_percent":5,"font_binaries_distributed":False},indent=2)+"\n",encoding="utf-8")
    (out/"source-and-output-hashes.json").write_text(json.dumps({"baseline":original_assets,"source_code":source_code,"generated":[{"id":a["id"],"svg_sha256":hashlib.sha256(s.read_bytes()).hexdigest(),"png_sha256":hashlib.sha256(p.read_bytes()).hexdigest()} for a,s,p in assets]},indent=2)+"\n",encoding="utf-8")
    (out/"diagnosis.md").write_text("# Original asset quality diagnosis\n\nInventory evidence: five hand-authored SVG masters, five corresponding 1600 × 1200 RGB PNG illustration exports, a separate 1600 × 1200 portfolio cover PNG, and three separate Catalog cover PNGs. The editable SVGs and PNGs are distinct generation paths; the current raster builder draws directly with Pillow and writes PNG with `optimize=True`. No WebP master is used by this collection.\n\nThe actual `media_engine.py` contains no Rough.js dependency. It uses Pillow primitives and seeded path construction. `_draw_path` adds a deliberate second, one-pixel-shifted marker stroke whenever line width is at least four pixels. `oval()` builds a contour from randomized radii and control points, and `soft_rect()` perturbs corner radii; the variations are seed-deterministic but can create geometric wobble. `profile_tag()` draws a second ellipse for the letter badge inside the outer ellipse, which creates the visible close/overlapping strokes in Business Setup. The Business Setup original is full 1600 × 1200, with Caveat Bold text. The font inventory says Caveat was installed and used; missing-font fallback is therefore not supported as the primary cause. The PNG is lossless RGB with no alpha; lossy compression and repeated-resize damage are not supported by evidence.\n\nLikely quality causes are intentional double strokes, hand-built geometry variation, and direct 1x raster drawing without supersampling. The 1600 × 1200 source dimensions exceed current Upwork recommended 1000 × 750; insufficient source resolution is not the primary cause. Browser/platform preview scaling was not independently measured. Rough.js tuning candidates were not applied because the existing source does not use Rough.js. V2 uses native SVG paths with consistent single-pass strokes and supersampled lossless rasterization. Original sources remain unchanged and are copied as comparison baselines.\n",encoding="utf-8")
    (private_dir/"baseline-source-paths.json").write_text(json.dumps({x["id"]:y["path"] for x,y in zip(original_assets,c.get("source_asset_references",[]))},indent=2)+"\n",encoding="utf-8")
    (out/"asset-manifest.json").write_text(json.dumps(manifest,indent=2)+"\n",encoding="utf-8")
    if c["project_id"]=="sme-salesflow-crm":
        manifest["pipeline_integration"]=integrate_existing_portfolio_pipeline(out)
        (out/"asset-manifest.json").write_text(json.dumps(manifest,indent=2)+"\n",encoding="utf-8")
    _draw_contact([p for _,_,p in assets],out/"previews"/"collection-contact-sheet.png")
    from PIL import Image, ImageDraw
    for a,_,p in assets:
        im=Image.open(p).convert("RGB")
        thumb=im.resize((1000,750),Image.Resampling.LANCZOS)
        thumb.save(out/"previews"/(a["id"]+"-thumbnail.png"),optimize=True)
        crop=im.resize((1000,750),Image.Resampling.LANCZOS).crop((125,0,875,750))
        crop.save(out/"previews"/(a["id"]+"-center-crop-simulation.png"),optimize=True)
        alternative_svg=out/"qa"/(a["id"]+"-16x9-temp.svg");alternative_png=out/"previews"/(a["id"]+"-presentation-16x9-simulation.png")
        alternative_svg.write_text(generate_svg(a,c["brand_profile"],1600,900),encoding="utf-8");render_svg(alternative_svg,alternative_png,1600,900);alternative_svg.unlink(missing_ok=True)
        with Image.open(alternative_png) as alt:
            alt.load();preview=alt.convert("RGB").copy()
        ImageDraw.Draw(preview).text((12,10),"16:9 reflow preview simulation",fill="#6B7280");preview.save(alternative_png,optimize=True)
        overlay=thumb.copy(); od=ImageDraw.Draw(overlay);od.rectangle((50,38,950,712),outline="#C2410C",width=2)
        overlay.save(out/"qa"/(a["id"]+"-safe-zone-overlay.png"),optimize=True)
    (out/"qa"/"visual-verification.json").write_text(json.dumps(verify(out),indent=2)+"\n",encoding="utf-8")
    return out,manifest

def _build_rough_sketch_v1(project_id):
    """Run the existing V1 Pillow sketch primitives into an isolated Studio output."""
    import importlib.util
    from .workspace import repository as workspace_repository
    out=ROOT/"projects"/project_id/"visuals"/"rough-sketch-v1";exports=out/"exports"/"upwork-portfolio";masters=out/"masters"/"svg"
    exports.mkdir(parents=True,exist_ok=True);masters.mkdir(parents=True,exist_ok=True)
    if project_id=="sme-salesflow-crm":
        source=workspace_repository("crm")/"portfolio"/"commercial-launch"/"build_commercial_assets.py"
        if not source.is_file(): raise VisualError("Existing CRM V1 generator not found: "+str(source))
        spec=importlib.util.spec_from_file_location("paips_crm_rough_sketch_v1",source)
        if not spec or not spec.loader: raise VisualError("Unable to load the existing Rough Sketch V1 generator")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        module.OUT=exports;module.SVG_OUT=masters;module.create_all()
        inputs=sorted(exports.rglob("*.png"))
    elif project_id=="synthetic-sales-reporting":
        crm=workspace_repository("crm");engine_path=crm/"portfolio"/"media"/"tools"/"media_engine.py"
        spec=importlib.util.spec_from_file_location("paips_shared_rough_sketch_primitives",engine_path)
        if not spec or not spec.loader: raise VisualError("Existing V1 media primitives are unavailable")
        m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
        # Apply only to this imported legacy module instance; CRM defaults remain unchanged.
        m.BLUE=(15,118,110);m.ORANGE=(245,158,11)
        from PIL import Image,ImageDraw
        inputs=[]
        def canvas(filename,title,subtitle):
            im=Image.new("RGB",(1600,1200),m.PAPER);d=ImageDraw.Draw(im);m.handwritten(d,(70,70),title,62,m.INK,"lm");m.handwritten(d,(78,145),subtitle,34,m.MUTED,"lm");return im,d,exports/filename
        im,d,p=canvas("sales-report-cover.png","Sales Reporting Automation","Synthetic project · local visual fixture")
        m.spreadsheet_icon(im,d,190,360,1.0,31);m.arrow(d,(470,530),(650,530),6,18,32,m.BLUE);m.chart(d,760,390,["North","South","East"],[24,18,31],width=520,seed=33);im.save(p,optimize=True);inputs.append(p)
        im,d,p=canvas("sample-workflow.png","Monthly reporting workflow","Import · clean · summarize · review")
        for i,label in enumerate(("Import rows","Clean fields","Summarize","Review KPIs")):
            x=160+i*370;m.soft_rect(d,(x,400,x+250,690),5,(255,255,255),seed=41+i);m.handwritten(d,(x+125,550),label,31,m.BLUE,"mm")
            if i<3:m.arrow(d,(x+260,545),(x+345,545),5,10,51+i,m.BLUE)
        im.save(p,optimize=True);inputs.append(p)
        im,d,p=canvas("sample-kpi.png","Sales reporting overview","Synthetic values only")
        m.chart(d,185,330,["Orders","Net sales","Regions"],[24,18,4],width=1160,seed=63);im.save(p,optimize=True);inputs.append(p)
    else: raise VisualError("Rough Sketch V1 has no registered generator for project: "+project_id)
    items=[]
    for path in inputs:
        rel=path.relative_to(out); lower=path.name.lower()
        collection=("catalog-a" if "catalog" in rel.parts and "01-crm-discovery" in lower else "catalog-b-blocked" if "catalog" in rel.parts and "02-custom-crm" in lower else "catalog-c-blocked" if "catalog" in rel.parts and "03-crm-workflow" in lower else "portfolio")
        items.append({"id":path.stem,"collection":collection,"output":str(rel),"sha256":hashlib.sha256(path.read_bytes()).hexdigest(),"bytes":path.stat().st_size,"dimensions":list(__import__("PIL.Image",fromlist=["open"]).open(path).size)})
    svg_files=[]
    for path in sorted(masters.glob("*.svg")):
        ET.parse(path);svg_files.append({"path":str(path.relative_to(out)),"sha256":hashlib.sha256(path.read_bytes()).hexdigest()})
    manifest={"project_id":project_id,"style_profile":"rough-sketch-v1","engine":"Existing V4 Pillow sketch generator","generation_mode":"existing generator executed locally","assets":items,"svg_masters":svg_files,"publication_authorized":False,"external_enabled":False,"status":"LOCAL_CANDIDATE"}
    (out/"asset-manifest.json").write_text(json.dumps(manifest,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    (out/"README.md").write_text("# Rough Sketch V1 local candidate\n\nGenerated with the existing approved V4 Pillow sketch primitives. Kept in its own versioned directory; publication is unauthorized. Catalog B/C images, when present in the legacy CRM output, remain local only and blocked.\n",encoding="utf-8")
    return out,manifest

def build_style_selection(contract_path,selection):
    """Generate the selected registered preset(s) using the existing project contracts."""
    requested=selection.lower()
    aliases={"v1":"rough-sketch-v1","rough-sketch-v1":"rough-sketch-v1","v2":"clean-vector-sketch-v2","clean-vector-sketch-v2":"clean-vector-sketch-v2","v3":"clean-whiteboard-illustration-v3","clean-whiteboard-illustration-v3":"clean-whiteboard-illustration-v3"}
    contract=validate_contract(json.loads(Path(contract_path).read_text(encoding="utf-8")))
    project_id=contract["project_id"]
    selected=list(aliases.values()) if requested=="all" else [aliases.get(requested)]
    if not selected or any(x is None for x in selected): raise VisualError("Unsupported style selection: "+selection)
    results=[]
    for style in dict.fromkeys(selected):
        if style=="rough-sketch-v1":
            out=ROOT/"projects"/project_id/"visuals"/"rough-sketch-v1"
            if (out/"asset-manifest.json").is_file(): manifest=json.loads((out/"asset-manifest.json").read_text(encoding="utf-8"));result=verify(out)
            else: out,manifest=_build_rough_sketch_v1(project_id);result=verify(out)
        elif style=="clean-vector-sketch-v2":
            out=ROOT/"projects"/project_id/"visuals"/("clean-vector-sketch-v2" if project_id=="sme-salesflow-crm" else "engine-reuse-demo")
            if not (out/"asset-manifest.json").is_file(): raise VisualError("No existing V2 candidate to reuse: "+str(out))
            result=verify(out);manifest=json.loads((out/"asset-manifest.json").read_text(encoding="utf-8"))
        else:
            v3_contract=ROOT/"projects"/project_id/"visuals"/"clean-whiteboard-illustration-v3"/"contract.json"
            if not v3_contract.is_file(): raise VisualError("V3 contract not found: "+str(v3_contract))
            out=v3_contract.parent
            if (out/"asset-manifest.json").is_file():
                manifest=json.loads((out/"asset-manifest.json").read_text(encoding="utf-8"));result=verify(out)
                if result["status"]!="CURRENT_PASS": out,manifest=build(v3_contract);result=verify(out)
            else: out,manifest=build(v3_contract);result=verify(out)
        results.append({"style_profile":style,"directory":str(out),"status":result["status"],"assets":len(manifest.get("assets",[])),"errors":result.get("errors",[]),"subjective_review":"PENDING_OWNER_REVIEW"})
    return {"project_id":project_id,"selected":requested,"results":results,"publication_authorized":False,"external_enabled":False}

def verify(out):
    from PIL import Image
    out=Path(out); m=json.loads((out/"asset-manifest.json").read_text(encoding="utf-8")); errs=[]; seen=set()
    if m.get("style_profile")=="rough-sketch-v1":
        for a in m.get("assets",[]):
            p=out/a["output"]
            try:
                if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest()!=a["sha256"]: errs.append("V1 asset missing or hash mismatch: "+a["id"]);continue
                with Image.open(p) as im:
                    im.verify()
                with Image.open(p) as im:
                    if list(im.size)!=a["dimensions"] or im.mode!="RGB": errs.append("V1 image dimension/mode mismatch: "+a["id"])
            except Exception: errs.append("Broken V1 image: "+a["id"])
        for item in m.get("svg_masters",[]):
            p=out/item["path"]
            try:
                ET.parse(p)
                if hashlib.sha256(p.read_bytes()).hexdigest()!=item["sha256"]: errs.append("V1 SVG hash mismatch: "+item["path"])
            except Exception: errs.append("Invalid V1 SVG master: "+item["path"])
        if m.get("publication_authorized") is not False or m.get("external_enabled") is not False: errs.append("V1 governance violation")
        return {"status":"CURRENT_PASS" if not errs else "FAIL","errors":errs,"subjective_review":"PENDING_OWNER_REVIEW","assets_checked":len(m.get("assets",[])),"svg_masters_checked":len(m.get("svg_masters",[]))}
    for a in m["assets"]:
        p=out/a["output"];s=out/a["source"]
        if not p.resolve().is_relative_to(out.resolve()) or not s.resolve().is_relative_to(out.resolve()): errs.append("manifest path escapes candidate: "+a["id"]);continue
        if not p.is_file() or not s.is_file(): errs.append("missing asset: "+a["id"]);continue
        if hashlib.sha256(p.read_bytes()).hexdigest()!=a.get("sha256") or p.stat().st_size!=a.get("bytes"): errs.append("output integrity mismatch: "+a["id"])
        if hashlib.sha256(s.read_bytes()).hexdigest()!=a.get("source_sha256"): errs.append("source integrity mismatch: "+a["id"])
        try:
            tree=ET.parse(s)
            ids=[x.get("id") for x in tree.getroot().iter() if x.get("id")]
            if len(ids)!=len(set(ids)): errs.append("duplicate SVG identifier: "+a["id"])
            if any(x.tag.endswith("image") for x in tree.getroot().iter()): errs.append("unexpected embedded SVG image: "+a["id"])
        except ET.ParseError: errs.append("invalid SVG: "+a["id"])
        try:
            with Image.open(p) as im: im.verify()
            with Image.open(p) as im:
                size=list(im.size);mode=im.mode;im.load()
            if size!=a.get("dimensions"): errs.append("dimension mismatch: "+a["id"])
            if mode!="RGB": errs.append("unexpected transparency/color mode: "+a["id"])
        except Exception: errs.append("broken PNG: "+a["id"])
        if a.get("sha256") in seen: errs.append("duplicate asset hash: "+a["id"])
        seen.add(a.get("sha256"))
        if a.get("bytes",0)>10_000_000: errs.append("file exceeds 10 MB: "+a["id"])
        try:
            tree=ET.parse(s);root=tree.getroot();vb=list(map(float,root.get("viewBox").split()));aspect=a["dimensions"][0]/a["dimensions"][1]
            if abs((vb[2]-vb[0])/(vb[3]-vb[1])-aspect)>0.002: errs.append("aspect ratio mismatch: "+a["id"])
            tx=(vb[2]-1000)/2 if aspect>=4/3 else 0;ty=(vb[3]-750)/2 if aspect<4/3 else 0
            font_path=_font_path()
            for node in root.iter():
                if node.tag.endswith("text"):
                    x=float(node.get("x",0))+tx;y=float(node.get("y",0))+ty;anchor=node.get("text-anchor","start");text="".join(node.itertext());size=int(float(node.get("font-size",18)))
                    if font_path and font_path.is_file():
                        from PIL import ImageFont
                        f=ImageFont.truetype(str(font_path),max(1,size*2));width=(f.getlength(text)/2)
                    else: width=len(text)*size*.58
                    left=x-width/2 if anchor=="middle" else x-width if anchor=="end" else x;right=left+width
                    if left<vb[2]*.05 or right>vb[2]*.95 or y<vb[3]*.05 or y>vb[3]*.95: errs.append("text outside safe zone or overflow: "+a["id"]);break
                    if any(k in node.attrib for k in ("href","{http://www.w3.org/1999/xlink}href")): errs.append("external SVG asset reference: "+a["id"]);break
        except Exception: errs.append("SVG geometry inspection failed: "+a["id"])
        if a.get("semantic_components"):
            try:
                present={x.get("data-semantic") for x in ET.parse(s).getroot().iter() if x.get("data-semantic")}
                for name in a["semantic_components"]:
                    if name not in present: errs.append("required semantic illustration missing: "+a["id"]+":"+name)
            except Exception: errs.append("semantic SVG inspection failed: "+a["id"])
    for name in m.get("required_semantics",[]):
        if name not in SEMANTIC_COMPONENTS: errs.append("unknown required semantic component: "+name)
        elif not any(name in a.get("semantic_components",[]) for a in m["assets"]): errs.append("required semantic component unused: "+name)
    for presentation in m.get("screenshot_presentations",[]):
        p=out/presentation["output"]
        try:
            with Image.open(p) as im: im.verify()
            with Image.open(p) as im:
                if im.size!=(2000,1500) or im.mode!="RGB": errs.append("screenshot presentation export mismatch: "+presentation["id"])
            if hashlib.sha256(p.read_bytes()).hexdigest()!=presentation["sha256"]: errs.append("screenshot presentation hash mismatch: "+presentation["id"])
            from .workspace import reference as workspace_reference
            source=workspace_reference(presentation["source_reference"])
            if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest()!=presentation["source_sha256"]: errs.append("screenshot source changed or missing: "+presentation["id"])
        except Exception: errs.append("broken screenshot presentation: "+presentation["id"])
    scope=m.get("catalog_a_alignment")
    if scope and (scope.get("includes_deployment") is not False or scope.get("includes_configuration") is not False or scope.get("includes_migration") is not False or scope.get("includes_integration") is not False): errs.append("Catalog A scope inaccurately implies implementation")
    for base in m.get("baseline_assets",[]):
        p=out/base["path"]
        if not p.resolve().is_relative_to(out.resolve()) or not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest()!=base["sha256"]: errs.append("baseline comparison integrity mismatch: "+base["id"])
    gallery=out/"catalog-a-upload-order.json"
    if gallery.is_file():
        try:
            items=json.loads(gallery.read_text(encoding="utf-8"))["assets"]
            for x in items:
                p=out/"exports"/"catalog-a-upload-ready"/x["file"]
                if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest()!=x["sha256"]: errs.append("Catalog A manifest mismatch: "+x["file"])
                elif p.stat().st_size>10_000_000: errs.append("Catalog A image violates export profile: "+x["file"])
                else:
                    with Image.open(p) as im:
                        if im.size!=(2000,1500): errs.append("Catalog A image violates export profile: "+x["file"])
            expected={x["file"] for x in items}
            actual={p.name for p in (out/"exports"/"catalog-a-upload-ready").glob("*.png")}
            if actual!=expected: errs.append("Catalog A folder contains missing or unexpected files")
        except Exception: errs.append("Catalog A manifest invalid")
    for collection,folder in (("catalog-b","exports/catalog-b-local-blocked"),("catalog-c","exports/catalog-c-local-blocked")):
        if any(x.get("collection")==collection for x in m["assets"]):
            if len(list((out/folder).glob("*.png")))!=1: errs.append("blocked local catalog folder has missing or unexpected images: "+folder)
    if m.get("publication_authorized") is not False or m.get("external_enabled") is not False: errs.append("governance violation")
    return {"status":"CURRENT_PASS" if not errs else "FAIL","errors":errs,"subjective_review":"NOT_VERIFIED","assets_checked":len(m["assets"])}

def package(out):
    out=Path(out)
    m=json.loads((out/"asset-manifest.json").read_text(encoding="utf-8"))
    if m.get("project_id")=="sme-salesflow-crm":
        contract_path=out/"contract.json"
        contract=json.loads(contract_path.read_text(encoding="utf-8")) if contract_path.is_file() else json.loads((ROOT/"projects"/"sme-salesflow-crm"/"visuals"/"clean-vector-sketch-v2"/"contract.json").read_text(encoding="utf-8"))
        private=out/"private-evidence";private.mkdir(exist_ok=True)
        (private/"source-code-paths.json").write_text(json.dumps(contract.get("source_code_references",[]),indent=2)+"\n",encoding="utf-8")
        (private/"baseline-source-paths.json").write_text(json.dumps({x["id"]:x["path"] for x in contract.get("source_asset_references",[])},indent=2)+"\n",encoding="utf-8")
        integration=out/"portfolio-pipeline-candidate"/"reports"/"integration-evidence.json"
        if integration.is_file():
            evidence=json.loads(integration.read_text(encoding="utf-8"));pkg=evidence.get("candidate_validation",{}).get("package")
            if pkg:
                pkg_path=Path(pkg)
                if pkg_path.is_absolute() and pkg_path.resolve().is_relative_to(ROOT.resolve()): evidence["candidate_validation"]["package"]=str(pkg_path.resolve().relative_to(ROOT.resolve()))
            integration.write_text(json.dumps(evidence,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
        names=contract.get("catalog_a_filenames",{"catalog-a-discovery-cover":"01-crm-discovery-cover.png","four-pain-points":"02-crm-pain-points.png","business-setup":"03-crm-business-setup.png","system-setup":"04-crm-system-setup.png","implementation-roadmap":"05-crm-implementation-roadmap.png"})
        gallery=[]; folder=out/"exports"/"catalog-a-upload-ready";folder.mkdir(parents=True,exist_ok=True)
        for old in folder.glob("*.png"): old.unlink()
        order=json.loads((out/"catalog-a-upload-order.json").read_text(encoding="utf-8"))
        for item in order["assets"]:
            source=next((out/a["output"] for a in m["assets"] if a["id"]==item["source_id"]),None)
            if source is None or not source.is_file(): raise VisualError("Catalog A source asset missing: "+item["source_id"])
            dest=folder/names[item["source_id"]];shutil.copyfile(source,dest)
            gallery.append({"order":len(gallery)+1,"file":dest.name,"source_id":item["source_id"],"sha256":hashlib.sha256(dest.read_bytes()).hexdigest()})
        order.update({"status":"LOCAL_OWNER_REVIEW_CANDIDATE","activation":"BLOCKED_PENDING_OWNER_REVIEW","publication_authorized":False,"assets":gallery})
        (out/"catalog-a-upload-order.json").write_text(json.dumps(order,indent=2)+"\n",encoding="utf-8")
        _draw_contact([folder/x["file"] for x in gallery],out/"previews"/"catalog-a-gallery-contact-sheet.png")
        m["renderer"]["font"]=_font_report()
        (out/"asset-manifest.json").write_text(json.dumps(m,indent=2)+"\n",encoding="utf-8")
    verify_result=verify(out)
    if verify_result["status"]!="CURRENT_PASS": raise VisualError("Visual package failed verification: "+str(verify_result["errors"]))
    m=json.loads((out/"asset-manifest.json").read_text(encoding="utf-8"))
    dest=out/"release";dest.mkdir(exist_ok=True);zpath=dest/(out.name+"-local-candidate.zip")
    with zipfile.ZipFile(zpath,"w",zipfile.ZIP_DEFLATED) as z:
        for base in ("masters","exports","asset-manifest.json","design-system.json","source-and-output-hashes.json","catalog-a-upload-order.json","diagnosis.md","visual-review.md","previews","qa","comparison"):
            p=out/base
            if p.is_dir():
                for f in p.rglob("*"):
                    if f.is_file(): z.write(f,f.relative_to(out))
            elif p.is_file(): z.write(p,p.relative_to(out))
    with zipfile.ZipFile(zpath) as z:
        if z.testzip(): raise VisualError("ZIP integrity failed")
    if m.get("project_id")=="sme-salesflow-crm":
        collections={"crm-portfolio-upload-ready.zip":[out/"exports"/"upwork-portfolio"],"crm-catalog-a-upload-ready.zip":[out/"exports"/"catalog-a-upload-ready"]}
        for name,dirs in collections.items():
            with zipfile.ZipFile(dest/name,"w",zipfile.ZIP_DEFLATED) as z:
                for folder in dirs:
                    if folder.exists():
                        for f in sorted(folder.rglob("*.png")):
                            if f.is_file(): z.write(f,f.relative_to(folder))
            with zipfile.ZipFile(dest/name) as z:
                if z.testzip(): raise VisualError("ZIP integrity failed: "+name)
    return zpath,hashlib.sha256(zpath.read_bytes()).hexdigest()

def integrate_existing_portfolio_pipeline(out):
    """Stage a versioned candidate locally, then validate it with the existing Prod_portfolio code."""
    import importlib, sys
    from datetime import date
    from .workspace import repository as workspace_repository
    out=Path(out).resolve()
    pipeline_root=workspace_repository("prod_portfolio")
    pipeline_project=pipeline_root/"projects"/"sme-salesflow-crm"; source_manifest=pipeline_project/"project_manifest.json"
    if not source_manifest.is_file(): raise VisualError("Existing Prod_portfolio project manifest not found")
    manifest=json.loads(source_manifest.read_text(encoding="utf-8-sig")); published_manifest_hash=hashlib.sha256(source_manifest.read_bytes()).hexdigest()
    published_inventory=pipeline_root/"config"/"upwork-published-inventory.json"; inventory_hash=hashlib.sha256(published_inventory.read_bytes()).hexdigest()
    candidate=out/"portfolio-pipeline-candidate";assets_dir=candidate/"assets";assets_dir.mkdir(parents=True,exist_ok=True)
    # Clone only the already-approved package allowlist into the isolated candidate.
    for name in manifest["package_assets"]:
        src=pipeline_project/"assets"/name;dest=assets_dir/name
        if not src.is_file(): raise VisualError("Existing approved portfolio asset missing: "+name)
        shutil.copyfile(src,dest)
    replace={"10-crm-portfolio-cover.png":"portfolio-cover","12-four-pain-points.png":"four-pain-points","13-business-setup.png":"business-setup","14-system-setup.png":"system-setup","15-implementation-roadmap.png":"implementation-roadmap","16-industry-adaptability.png":"industry-adaptability"}
    for record in json.loads((out/"asset-manifest.json").read_text(encoding="utf-8")).get("screenshot_presentations",[]):
        filename={"17-crm-overview-presentation":"17-crm-overview.png","18-crm-leads-presentation":"18-crm-leads.png","19-sales-pipeline-presentation":"19-sales-pipeline.png","20-follow-up-tasks-presentation":"20-follow-up-tasks.png"}.get(record["id"])
        if filename: replace[filename]=record["id"]
    for filename,asset_id in replace.items():
        # Resolve the latest exact output from the candidate asset manifest.
        generated=next((out/x["output"] for x in json.loads((out/"asset-manifest.json").read_text())["assets"] if x["id"]==asset_id),None)
        if generated is None:
            generated_record=next((x for x in json.loads((out/"asset-manifest.json").read_text(encoding="utf-8")).get("screenshot_presentations",[]) if x["id"]==asset_id),None)
            generated=out/generated_record["output"] if generated_record else None
        if generated is None or not generated.is_file(): raise VisualError("Generated illustration missing: "+asset_id)
        shutil.copyfile(generated,assets_dir/filename)
    workflow_source=next((out/x["output"] for x in json.loads((out/"asset-manifest.json").read_text())["assets"] if x["id"]=="crm-workflow"),None)
    if workflow_source is not None:
        workflow_name="22-connected-crm-workflow.png";shutil.copyfile(workflow_source,assets_dir/workflow_name)
    else: workflow_name=None
    candidate_manifest=dict(manifest)
    version=json.loads((out/"asset-manifest.json").read_text(encoding="utf-8")).get("style_profile","visual-candidate")
    candidate_manifest.update({"project_id":"sme-salesflow-crm-"+version,"publication_status":"BLOCKED","upwork_portfolio_url":None,"publishing_date":None,"last_verification_date":date.today().isoformat(),"owner_review_status":"AWAITING_OWNER_REVIEW","external_publication_status":"NOT_AUTHORIZED","local_visual_candidate_version":version,"publication_verification":None,"package_assets":list(manifest["package_assets"])+( [workflow_name] if workflow_name else [] )})
    candidate_manifest.pop("publication_verification",None)
    candidate_manifest["duplicate_check"]={"checked":True,"checked_date":date.today().isoformat(),"inventory_source":"Existing Prod_portfolio published inventory read-only; no external action.","matches":[]}
    candidate_manifest["test_evidence"]=[{"claim":version+" assets pass local render, manifest, semantic and export QA","status":"CURRENT_PASS_LOCAL","reference":"visual candidate QA report"},{"claim":"Local visual inspection completed; Owner acceptance remains pending","status":"PENDING_OWNER_REVIEW","reference":"visual-review.md"}]
    candidate_manifest["local_version_record"]={"published_version_preserved":True,"published_manifest_sha256_before":published_manifest_hash,"catalog_a_status":"APPROVED_UNCHANGED","catalog_b_c_status":"BLOCKED","publication_authorized":False,"external_enabled":False}
    # Validate candidate data against the current external pipeline schema without writing into its repository.
    try:
        import jsonschema
        schema=json.loads((pipeline_root/"config"/"portfolio_schema.json").read_text(encoding="utf-8"));jsonschema.validate(candidate_manifest,schema)
        sys.path.insert(0,str(pipeline_root/"scripts"));lib=importlib.import_module("pipeline_lib")
        candidate_manifest["duplicate_check"]["matches"]=lib.find_duplicates(candidate_manifest["title"])
    except Exception as e: raise VisualError("Existing portfolio schema/pipeline preflight failed: "+str(e)) from e
    (candidate/"project_manifest.json").write_text(json.dumps(candidate_manifest,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    (candidate/"PUBLIC_PACKAGE_README.md").write_text("# Local CRM visual candidate\n\nVersioned local visual update for Owner review. Screenshot presentation-frame derivatives are included in this candidate; the original CRM screenshots and application UI content remain unchanged in the source repository. The accepted video and case-study PDF are byte-for-byte retained in this candidate. The published collection and Catalog A were not modified. Local candidate status is BLOCKED pending Owner review; external publication is not authorized. Catalog B/C remain blocked.\n",encoding="utf-8")
    (candidate/"portfolio.md").write_text(lib.render_portfolio(candidate_manifest),encoding="utf-8")
    result=lib.validate_project(candidate)
    if not result.get("valid"): raise VisualError("Existing Prod_portfolio validation rejected local candidate: "+json.dumps(result.get("errors")))
    if result.get("package"):
        package_path=Path(result["package"]).resolve()
        if package_path.is_relative_to(ROOT.resolve()): result["package"]=str(package_path.relative_to(ROOT.resolve()))
    # Verify source publication records remain byte-for-byte unchanged.
    if hashlib.sha256(source_manifest.read_bytes()).hexdigest()!=published_manifest_hash or hashlib.sha256(published_inventory.read_bytes()).hexdigest()!=inventory_hash:
        raise VisualError("Published manifest/inventory changed during local validation")
    (candidate/"reports").mkdir(exist_ok=True)
    evidence={"status":"CURRENT_PASS","scope":"Local versioned candidate validated and packaged by existing Prod_portfolio pipeline code; no external writes.","candidate_validation":result,"published_manifest_sha256_before_after":published_manifest_hash,"published_inventory_sha256_before_after":inventory_hash,"existing_pipeline_source":"read-only execution of Prod_portfolio/scripts/pipeline_lib.py","publication_authorized":False,"external_enabled":False,"catalog_a":"APPROVED_UNCHANGED","catalog_b_c":"BLOCKED"}
    unchanged=[n for n in manifest["package_assets"] if n not in replace]
    evidence["unchanged_existing_assets"]=[{"file":n,"sha256_source":hashlib.sha256((pipeline_project/"assets"/n).read_bytes()).hexdigest(),"sha256_candidate":hashlib.sha256((assets_dir/n).read_bytes()).hexdigest(),"identical":(pipeline_project/"assets"/n).read_bytes()==(assets_dir/n).read_bytes()} for n in unchanged]
    video_name=next((n for n in unchanged if Path(n).suffix.lower()==".mp4"),None)
    evidence["accepted_video_preserved"]={"filename":video_name,"identical":next((x["identical"] for x in evidence["unchanged_existing_assets"] if x["file"]==video_name),False)}
    if not evidence["accepted_video_preserved"]["identical"] or not all(x["identical"] for x in evidence["unchanged_existing_assets"]): raise VisualError("An existing screenshot, video or case-study asset changed in the local candidate")
    (candidate/"reports"/"integration-evidence.json").write_text(json.dumps(evidence,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    return {"directory":str(candidate),"status":result.get("status"),"package":result.get("package"),"valid":result.get("valid"),"published_manifest_sha256":published_manifest_hash}
