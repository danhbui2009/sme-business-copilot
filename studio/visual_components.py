"""Reusable, deterministic semantic line-art components for portfolio vectors."""
from __future__ import annotations

SEMANTIC_COMPONENTS = {
    "customer-contact", "lead-card", "qualified-lead", "customer-segments", "sales-owner",
    "calendar-followup", "database", "connected-records", "configuration-controls", "workspace-form",
    "sales-pipeline", "analytics", "validation-checklist", "handover-document", "b2b-services",
    "distribution-logistics", "consulting", "agency", "scattered-data", "workflow-review", "reporting-kpi"
}


def glyph(name: str, x: float, y: float, size: float, brand: dict) -> str:
    """Draw one consistent 100-unit vector icon at (x,y), with stable geometry."""
    if name not in SEMANTIC_COMPONENTS:
        raise ValueError(f"Unknown semantic component: {name}")
    ink=brand.get("ink","#262626"); blue=brand.get("blue","#2563A5"); orange=brand.get("primary","#C2410C")
    pale=brand.get("pale_orange","#FFF7ED"); grey=brand.get("medium_grey","#6B7280")
    s=f'<g data-semantic="{name}" transform="translate({x:g} {y:g}) scale({size/100:g})" fill="none" stroke="{ink}" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round">'
    def rect(a,b,c,d,r=7,fill="white",stroke=ink): return f'<rect x="{a}" y="{b}" width="{c}" height="{d}" rx="{r}" fill="{fill}" stroke="{stroke}"/>'
    def circle(a,b,r,fill="white",stroke=ink): return f'<circle cx="{a}" cy="{b}" r="{r}" fill="{fill}" stroke="{stroke}"/>'
    def path(d,stroke=ink,fill="none",width=3.2): return f'<path d="{d}" stroke="{stroke}" fill="{fill}" stroke-width="{width}"/>'
    if name=="customer-contact":
        s+=rect(12,13,76,74,9)+circle(35,39,12,pale)+path("M20 69 Q35 51 50 69")+path("M59 33 H79",grey)+path("M59 45 H79",grey)+path("M59 57 H73",blue)
    elif name in {"lead-card","qualified-lead"}:
        s+=rect(20,9,59,82,7)+path("M31 28 H68",grey)+path("M31 42 H68",grey)+path("M31 56 H55",grey)+circle(64,72,12,"#EAF5EC" if name=="qualified-lead" else pale,blue if name=="qualified-lead" else ink)
        if name=="qualified-lead": s+=path("M58 72 L63 77 L71 66",blue,width=3.8)
    elif name=="customer-segments":
        s+=circle(28,31,11,pale)+circle(50,25,12,"white")+circle(73,31,11,pale)+path("M10 66 Q28 44 44 66")+path("M31 72 Q50 43 69 72")+path("M56 66 Q74 44 91 66")+rect(14,76,25,10,4,"#FFF7ED",orange)+rect(61,76,25,10,4,"#FFF7ED",orange)
    elif name=="sales-owner":
        s+=circle(39,30,13,pale)+path("M17 73 Q39 47 61 73")+circle(74,68,16,"white",blue)+path("M67 68 L72 73 L82 61",blue,width=3.8)
    elif name=="calendar-followup":
        s+=rect(11,17,62,67,8,pale)+path("M11 34 H73",ink)+path("M25 10 V25 M59 10 V25")+path("M25 48 H34 M43 48 H52 M25 62 H34",grey)+circle(72,70,19,"white",blue)+path("M72 58 V70 L81 75",blue)
    elif name=="database":
        s+=path("M18 24 C18 8 82 8 82 24 C82 40 18 40 18 24 Z",blue,pale)+path("M18 24 V70 C18 87 82 87 82 70 V24")+path("M18 47 C18 63 82 63 82 47",ink)+path("M18 70 C18 86 82 86 82 70",ink)
    elif name=="connected-records":
        s+=rect(4,34,27,34,5,"white",blue)+rect(36,11,28,34,5,pale,ink)+rect(68,34,28,34,5,"white",blue)+path("M31 50 H36 M64 28 Q83 28 83 34")+path("M13 46 H22 M13 56 H22 M45 24 H55 M77 46 H87",grey)
    elif name=="configuration-controls":
        s+=path("M15 25 H85 M15 50 H85 M15 75 H85",grey,width=4)+circle(37,25,8,pale,orange)+circle(65,50,8,pale,orange)+circle(48,75,8,pale,orange)
    elif name=="workspace-form":
        s+=rect(8,13,84,68,8,"white",ink)+path("M8 29 H92",ink)+circle(18,21,2,orange,orange)+circle(25,21,2,blue,blue)+rect(18,39,24,29,4,pale,orange)+path("M51 43 H81 M51 53 H81 M51 63 H73",grey)+path("M36 81 V90 M64 81 V90 M28 90 H72")
    elif name=="sales-pipeline":
        for i,cx in enumerate((14,38,62,86)):
            if i<3:s+=path(f"M{cx+7} 46 H{cx+17}",blue,width=3.4)
            s+=circle(cx,46,7,"#FFF7ED" if i==0 else "white",orange if i==0 else ink)
        s+=path("M12 69 H88",grey,width=2)+rect(13,75,17,11,3,pale,orange)+rect(37,75,17,11,3,"white",blue)+rect(61,75,17,11,3,"white",blue)
    elif name in {"analytics","reporting-kpi"}:
        s+=path("M15 16 V81 H88",ink,width=3.4)+rect(25,58,11,23,3,"#DBEAFE",blue)+rect(45,43,11,38,3,"#DBEAFE",blue)+rect(65,29,11,52,3,pale,orange)+path("M24 48 L49 33 L70 21 L86 25",blue,width=3.2)+circle(49,33,3,blue,blue)+circle(70,21,3,blue,blue)
    elif name=="validation-checklist":
        s+=rect(17,9,66,82,7,"white",ink)+path("M31 31 L36 36 L44 26 M53 32 H71",blue,width=3)+path("M31 52 L36 57 L44 47 M53 53 H71",blue,width=3)+path("M31 73 L36 78 L44 68 M53 74 H71",blue,width=3)
    elif name in {"handover-document","workflow-review"}:
        s+=rect(11,11,55,76,7,"white",ink)+path("M23 30 H53 M23 43 H53 M23 56 H46",grey)+path("M49 68 H88 M77 57 L88 68 L77 79",blue,width=3.8)
    elif name=="b2b-services":
        s+=rect(19,30,62,53,8,"white",ink)+path("M34 30 V21 Q34 14 42 14 H58 Q66 14 66 21 V30 M19 49 H81 M44 49 V57 H56 V49",blue,width=3.4)+circle(36,68,4,pale,orange)+circle(64,68,4,pale,orange)
    elif name=="distribution-logistics":
        s+=path("M12 33 L50 13 L88 33 V76 L50 92 L12 76 Z",ink,pale)+path("M12 33 L50 53 L88 33 M50 53 V92 M31 23 L69 43",blue,width=3.2)+path("M4 15 H24 M4 15 L11 8 M4 15 L11 22",orange,width=3.4)
    elif name=="consulting":
        s+=circle(30,29,12,pale)+circle(71,29,12,"white",blue)+path("M10 70 Q30 43 50 70 M51 70 Q71 43 91 70")+rect(36,49,28,26,6,"white",orange)+path("M42 67 L48 60 L54 63 L60 55",blue,width=3)
    elif name=="agency":
        s+=rect(9,20,48,57,7,"white",ink)+path("M19 33 H47 M19 45 H47 M19 57 H38",grey)+path("M71 15 L76 31 L92 36 L76 41 L71 58 L66 41 L50 36 L66 31 Z",orange,pale,width=3)+circle(77,75,10,"#EAF5EC",blue)
    elif name=="scattered-data":
        s+='<g transform="rotate(-10 30 45)">'+rect(4,24,39,50,4,"white",ink)+path("M12 36 H34 M12 45 H34 M12 54 H28",grey)+"</g>"+'<g transform="rotate(9 68 45)">'+rect(53,15,41,53,4,pale,orange)+path("M61 28 H85 M61 38 H85 M61 48 H77",grey)+"</g>"+path("M40 82 L48 82 M55 82 L63 82",blue,width=2.5)+circle(50,82,2,orange,orange)
    return s+"</g>"
