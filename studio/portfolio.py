from __future__ import annotations
import json, re
from pathlib import Path
from .core import ROOT, safe_project_dir, atomic_json

REQUIRED = ["product-profile.json", "product-brief.md", "portfolio-case-study.md", "portfolio-description.md", "upwork-portfolio-draft.md", "upwork-project-catalog-draft.md", "service-packages.md", "pricing-assumptions.md", "demo-script.md", "screenshot-checklist.md", "proposal-template.md", "client-requirements-checklist.md", "acceptance-checklist.md", "delivery-timeline.md", "support-and-maintenance.md", "production-readiness.md", "commercial-readiness.md", "public-evidence-manifest.json"]
SECRET_PATTERNS = [r"(?i)(api[_-]?key|password|secret|token)\s*[:=]\s*['\"]?\S+", r"(?i)-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", r"(?i)[A-Z]:\\[^\\]+\\[^\\]+"]

def _md(profile):
    name=profile.get("product_name","Product")
    return {
"product-brief.md": f"# {name} — Product brief\n\n## Problem\n{profile.get('customer_problem','[Owner input required]')}\n\n## Target market\n{profile.get('target_market','[Owner input required]')}\n\n## Value\n{profile.get('product_description','[Owner input required]')}\n\n## MVP and constraints\n{', '.join(profile.get('verified_features', [])) or '[Features need evidence]'}\n\nNo customer results or guaranteed ROI are claimed.\n",
"portfolio-case-study.md": f"# {name} — case study\n\n## Context\n{profile.get('customer_problem','[Owner input required]')}\n\n## Product\n{profile.get('product_description','[Owner input required]')}\n\n## Verified scope\n"+"\n".join(f"- {x}" for x in profile.get("verified_features",[]) or ["No verified feature list supplied."]) + f"\n\n## Evidence\n"+"\n".join(f"- {x}" for x in profile.get("verified_test_evidence",[]) or ["NOT_VERIFIED: Owner must provide current test reports."]) + f"\n\n## Limitations\n"+"\n".join(f"- {x}" for x in profile.get("known_limitations",[]) or ["[Owner input required]"]) + "\n\nThis is an independently developed product demonstration; no client, testimonial, revenue, or ROI claim is made.\n",
"portfolio-description.md": f"{profile.get('product_name','Product')} is a {profile.get('product_description','[Owner input required]')} Built with {', '.join(profile.get('technology_stack',[]) or ['[stack not verified]'])}. Demonstrated using synthetic data where applicable. No client outcomes or production deployment are implied.\n",
"upwork-portfolio-draft.md": f"# Upwork portfolio draft — {name}\n\n**Summary:** {profile.get('product_description','[Owner input required]')}\n\n**Evidence-backed scope:** {', '.join(profile.get('verified_features',[]) or ['[add verified features]'])}\n\n**Skills:** {', '.join(profile.get('technology_stack',[]) or ['[verify skills]'])}\n\n**Limitations:** {', '.join(profile.get('known_limitations',[]) or ['[Owner input required]'])}\n\nStatus: DRAFT. Character limits and current marketplace fields: NOT_VERIFIED.\n",
"upwork-project-catalog-draft.md": f"# Project Catalog draft — {name}\n\n**Service title:** Configure or plan a practical {name} workflow\n\n**Summary:** {profile.get('product_description','[Owner input required]')}\n\n## Package scope\nStarter: discovery and workflow review.\nStandard: documented requirements and configuration blueprint.\nAdvanced: expanded workflow blueprint and acceptance plan.\n\nAll pricing/timelines are assumptions pending Owner approval. Draft only; current field requirements NOT_VERIFIED.\n",
"service-packages.md": "# Service packages\n\n| Tier | Target | Scope and deliverables | Exclusions | Inputs | Effort estimate | Revisions | Deployment/support | Pricing |\n|---|---|---|---|---|---|---|---|---|\n| Starter | Small team validating fit | Discovery, workflow notes | Build, migration, deployment | Process, sample synthetic data | 1–2 days estimate | 1 | Not included | Owner estimate required |\n| Standard | Team needing a blueprint | Requirements, data model, acceptance plan | Production installation | Approved requirements | 3–5 days estimate | 1 | Separate scope | Owner estimate required |\n| Advanced | Team with multiple workflow needs | Expanded blueprint and phased delivery plan | Unapproved integrations | Stakeholder input | 5–10 days estimate | 2 | Separate contract | Owner estimate required |\n",
"pricing-assumptions.md": "# Pricing assumptions\n\nNo market-verified price is asserted. Set estimates only from Owner-approved hourly/day rate, scope, taxes, platform fees, contingency, and support terms. Prior catalog prices from external evidence are not reused as current recommendations.\n",
"demo-script.md": "# Demo script (5–7 minutes)\n\n1. State the target problem and that the demo uses synthetic data.\n2. Show the overview and explain only verified counts/features.\n3. Follow one sample record through the available workflow.\n4. Show limitations and unverified production gates.\n5. Close with discovery questions; make no outcome guarantees.\n",
"screenshot-checklist.md": "# Screenshot checklist\n\n- Capture only Owner-approved public-safe screens.\n- Confirm synthetic data; remove account, deployment, email, sheet IDs, and internal paths.\n- Match each screenshot to a verified feature.\n- Record asset hash and source evidence privately.\n- Review image visually before publication.\n",
"proposal-template.md": "# Proposal template (draft)\n\nHello,\n\nI can help clarify your workflow and define a practical CRM implementation scope. Before recommending a build, I would confirm your current process, user roles, data boundaries, required reports, and acceptance criteria.\n\nRelevant evidence: [insert verified artifact only].\n\nProposed deliverables: [scope]. Exclusions: [scope]. Timeline and price: [Owner-approved estimate].\n\nThis message is a reusable draft; review against the job and never send automatically.\n",
"client-requirements-checklist.md": "# Client requirements checklist\n\n- Current workflow and pain points\n- User roles and permission expectations\n- Record types, fields, volume, and retention\n- Sample data stripped of personal/confidential information\n- Reports and business rules\n- Integrations and system ownership\n- Hosting, access, backup, and recovery expectations\n- Acceptance criteria and named approver\n- Budget, timeline, support window\n",
"acceptance-checklist.md": "# Acceptance checklist\n\n- [ ] Agreed roles and permissions verified\n- [ ] Core workflows pass against approved fixtures\n- [ ] Data validation and error handling pass\n- [ ] Security/privacy review completed\n- [ ] Installation and rollback rehearsed\n- [ ] Customer signs acceptance against agreed criteria\n- [ ] Handover, backup, and support scope provided\n",
"delivery-timeline.md": "# Delivery timeline (estimate only)\n\nDiscovery: 1–2 days. Requirements and blueprint: 2–4 days. Implementation and verification: scoped after discovery. Client review and correction: schedule depends on access and feedback. Dates are not commitments until agreed in writing.\n",
"support-and-maintenance.md": "# Support and maintenance\n\nSupport hours, response target, warranty, change requests, hosting responsibility, backups, incident handling, and recurring fee require a separate Owner-approved agreement. No service level is implied by this draft.\n",
"production-readiness.md": "# Production readiness\n\n- Build/release artifacts: NOT_VERIFIED from Studio run\n- Security and data protection: NOT_VERIFIED\n- Deployment procedure: NOT_VERIFIED\n- Backup/recovery/rollback: NOT_VERIFIED\n- Monitoring and operating cost: NOT_VERIFIED\n- External deployment authorization: DISABLED\n",
"commercial-readiness.md": "# Commercial readiness\n\nTechnical product packaging can support a discovery conversation. Client delivery and implementation are blocked pending security, permissions, workflow, repeatable installation, and handover evidence. Marketplace drafts are not published by this tool.\n"}

def scan_public(text):
    return [p for p in SECRET_PATTERNS if re.search(p, text)]

def package(profile_path: Path, project_id: str):
    profile=json.loads(profile_path.read_text(encoding="utf-8"))
    if not profile.get("product_name"): raise ValueError("profile requires product_name")
    dest=safe_project_dir(project_id)/"commercial"
    dest.mkdir(parents=True,exist_ok=True)
    profile.setdefault("owner_approved_public_information", [])
    profile.setdefault("known_limitations", [])
    profile.setdefault("deployment_status", "NOT_VERIFIED")
    profile.setdefault("support_requirements", "Owner input required")
    profile.setdefault("data_handling_constraints", "Owner input required")
    profile.setdefault("license_information", "NOT_VERIFIED")
    files={"product-profile.json":json.dumps(profile,indent=2,ensure_ascii=False)+"\n",**_md(profile)}
    public_refs=[r for r in profile.get("evidence_references",[]) if not isinstance(r,dict) or r.get("visibility")!="INTERNAL"]
    evidence={"status":"DRAFT", "verified_features":profile.get("verified_features",[]), "verified_test_evidence":profile.get("verified_test_evidence",[]), "evidence_references":public_refs, "source_assets":profile.get("screenshot_references",[]), "synthetic_data":profile.get("synthetic_data",False), "owner_approved_public_information":profile.get("owner_approved_public_information",[]), "marketplace_requirements":"NOT_VERIFIED", "publication_authorized":False}
    files["public-evidence-manifest.json"]=json.dumps(evidence,indent=2,ensure_ascii=False)+"\n"
    violations={name:scan_public(content) for name,content in files.items() if scan_public(content)}
    if violations: raise ValueError("public package secret/privacy scan failed: "+json.dumps(violations))
    for name,content in files.items(): (dest/name).write_text(content,encoding="utf-8",newline="\n")
    return dest, sorted(files)
