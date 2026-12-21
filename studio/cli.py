from __future__ import annotations
import argparse, json, sys
from pathlib import Path
from . import __version__
from .core import ROOT, TYPES, STATUSES, get_project, list_projects, register, update_project, route, atomic_json, load_json, safe_project_dir, now
from .frameworks import integration_status
from .portfolio import package
from .workflow import get_state, initialize_crm_state, generate_handoff, clipboard_copy, select_next, run_work_item
from .visuals import build as build_visuals, build_style_selection as build_visual_styles, verify as verify_visuals, package as package_visuals, capability_descriptor, initialize_contract as initialize_visual_contract
from .workspace import diagnose as diagnose_workspace, configure as configure_workspace, repository as workspace_repository

def production(data):
    if not isinstance(data,dict): raise ValueError("production evidence must be a JSON object")
    issues=data.get("issues",[])
    if not isinstance(issues,list) or any(not isinstance(i,dict) for i in issues): raise ValueError("issues must be an array of objects")
    blockers=[i for i in issues if i.get("severity") in {"P0","P1"} and i.get("status","OPEN") not in {"RESOLVED","CLOSED"}]
    readiness="FAIL" if blockers else "NOT_VERIFIED"
    controls=["build_artifacts","environment_requirements","dependency_versions","configuration","secret_management","security","data_protection","deployment_procedure","backup_and_recovery","rollback","monitoring","operating_cost"]
    supplied=data.get("controls",{})
    if not isinstance(supplied,dict): raise ValueError("controls must be an object")
    assessments={key:supplied.get(key,{"status":"NOT_VERIFIED","evidence":None}) for key in controls}
    for key, item in assessments.items():
        if not isinstance(item,dict): raise ValueError(f"control {key} must be an object")
        if item.get("status") not in {"CURRENT_PASS","HISTORICAL_PASS","NOT_VERIFIED","FAIL","DEFERRED","NOT_APPLICABLE"}:
            item["status"]="NOT_VERIFIED"
    ready=not blockers and all(v["status"] in {"CURRENT_PASS","NOT_APPLICABLE"} for v in assessments.values())
    if ready: readiness="CURRENT_PASS"
    elif blockers or any(v["status"]=="FAIL" for v in assessments.values()): readiness="FAIL"
    evidence=data.get("evidence_statuses",{})
    if not isinstance(evidence,dict) or any(v not in {"CURRENT_PASS","HISTORICAL_PASS","NOT_VERIFIED","FAIL","DEFERRED","NOT_APPLICABLE"} for v in evidence.values()): raise ValueError("evidence_statuses must map labels to valid verification statuses")
    return {"technical_classification":"DEVELOPMENT_READY" if ready else ("BLOCKED" if blockers else "NOT_VERIFIED"), "readiness_status":readiness, "controls":assessments, "blockers":blockers, "evidence_statuses":evidence, "external_deployment_authorized":False, "release_classification":"DEVELOPMENT_READY" if ready else "NOT_RELEASE_READY", "notices":["Missing evidence remains NOT_VERIFIED.","Historical evidence is not promoted to CURRENT_PASS.","Local readiness does not grant external deployment authorization."]}

def _contract_base(project, route_result):
    return f"""# Master Execution Prompt — {project['project_name']}\n\n## Business outcome\n{project['business_problem']}\n\n## Repository discovery\nInspect the repository at `{project['repository_path']}` and its instructions before editing. Respect existing architecture and data boundaries.\n\n## Scope and non-goals\nImplement the smallest complete workflow that meets the acceptance criteria. Avoid unrelated refactors, paid services, global configuration changes, and automatic external actions.\n\n## Acceptance criteria\n- Core user workflow works end-to-end.\n- Data and business rules are validated.\n- Installation and quick start are reproducible.\n- Evidence records distinguish CURRENT_PASS, HISTORICAL_PASS, NOT_VERIFIED, FAIL, DEFERRED, and NOT_APPLICABLE.\n\n## Authorization\nStudio-local changes only unless explicit Product Owner authorization says otherwise. External actions, deployment, publication, client messages, paid APIs, and Git push are disabled.\n\n## Execution plan\n1. Discover repository, environment, and tests.\n2. Implement scoped changes.\n3. Run critical tests and repair genuine failures.\n4. Review security, privacy, dependencies, and regression risk.\n5. Record evidence and blockers.\n\n## Tests and repair\nRun relevant critical checks; do not weaken assertions to force a pass. On failure, find root cause, make the smallest authorized fix, and rerun affected checks.\n\n## Deliverables\nWorking implementation, test evidence, release/readiness assessment, quick start, known issues, and artifact references.\n\n## Route\nExecution mode: {route_result['execution_mode']}\nRoles: {', '.join(route_result['agent_roles'])}\nFramework guidance: {', '.join(route_result['frameworks'])}\n\n## Stop conditions\nStop affected work for credential exposure, external modification, paid action, destructive operation, unresolved P0, or missing Owner decision. Continue unaffected local work.\n"""

def contract(project, route_result):
    result=_contract_base(project,route_result)
    result=result.replace("External actions, deployment, publication, client messages, paid APIs, and Git push are disabled.", "External actions, deployment, publication, client messages, paid APIs, and Git push are disabled. `READ_ONLY_PREFLIGHT` is separate and disabled by default; it does not override the active prohibition on private client-data access. No live adapter is available.")
    guidance="\n## Selected Studio-local guidance\nRead only the applicable PAIPS fallback instructions: `skills/planning/SKILL.md`, `skills/implementation/SKILL.md`, `skills/verification/SKILL.md`, `skills/production/SKILL.md`, `skills/portfolio/SKILL.md`, and `skills/commercialization/SKILL.md`. These are original Studio notes, not upstream framework content.\n"
    return result.replace("\n## Route\n", guidance+"\n## Route\n")

def reconcile_crm_uat(source: Path):
    """Reconcile dated owner-supplied UAT reports without opening or mutating CRM."""
    results_path=source/"reports"/"uat-03"/"test-results.json"
    live_path=source/"docs"/"client-delivery"/"won-lost-live-report.md"
    try:
        result=json.loads(results_path.read_text(encoding="utf-8-sig"))
        live=live_path.read_text(encoding="utf-8-sig")
    except (OSError,json.JSONDecodeError):
        return {"status":"NOT_VERIFIED","scope":{},"references":[]}
    same_day=result.get("recorded_at")==now()[:10]
    current=result.get("current_live",{})
    wonlost=current.get("client_a_won_and_lost_closure",{})
    dashboard=current.get("client_a_dashboard_card_reconciliation",{})
    positive={
        "lead_assignment_qualification_conversion": all(current.get(k)=="PASS" for k in ["client_a_company_contact_lead_assignment_qualification","client_a_lead_conversion_and_linked_opportunity"]),
        "followup_and_interaction_persistence": current.get("client_a_followup_interaction_completion")=="PASS",
        "one_won_and_one_lost_readback": wonlost.get("status")=="PASS_FOR_ONE_EACH" and wonlost.get("won_probability")==1.0 and wonlost.get("lost_probability")==0.0 and wonlost.get("lost_reason_persisted") is True and wonlost.get("history_rows")==5 and all(x in live for x in ["Outcome=Won","Probability=100%","Outcome=Lost","Probability=0%","LostReason=Selected another provider"]),
        "dashboard_sheet_reconciliation": dashboard.get("status")=="PASS" and dashboard.get("expected_actual",{}).get("opportunities")==2 and dashboard.get("distributions",{}).get("opportunity_stage")=={"won":1,"lost":1} and "Dashboard" in live and "spreadsheet states reconcile" in live
    }
    status="CURRENT_PASS" if same_day and all(positive.values()) else ("HISTORICAL_PASS" if all(positive.values()) else "NOT_VERIFIED")
    return {"status":status,"evidence_date":result.get("recorded_at"),"basis":"Owner-supplied UAT-03-R1 report with live UI and spreadsheet row readback; not independently re-executed by PAIPS-002.","scope":{k:(status if passed else "NOT_VERIFIED") for k,passed in positive.items()},"not_verified":["duplicate conversion","live negative-close regressions","independent identity/access","concurrency","Client B runtime","repeatable template installation","restore test","client handover"],"references":["reports/uat-03/test-results.json","reports/uat-03/execution-checkpoints.json","docs/client-delivery/won-lost-live-report.md","docs/verified-test-evidence.md"]}

def pilot():
    source=workspace_repository("prod_portfolio")/"projects"/"sme-salesflow-crm"
    if not source.exists(): raise ValueError("preferred read-only CRM pilot source not found")
    manifest=json.loads((source/"project_manifest.json").read_text(encoding="utf-8-sig"))
    crm_source=workspace_repository("crm")
    crm_evidence=reconcile_crm_uat(crm_source)
    profile={"visibility":"INTERNAL_OWNER_WORKING_PROFILE_DO_NOT_PUBLISH","product_name":"SME SalesFlow CRM","customer_problem":manifest.get("business_problem"),"target_market":"SME owners, sales managers, and operations teams","product_description":manifest.get("solution"),"core_functionality":manifest.get("deliverables",[]),"business_benefits":[manifest.get("business_value")],"technology_stack":manifest.get("technology_stack",[]),"verified_features":["Connected company, contact and lead context","Configured opportunity stages and stage history","Follow-up task and interaction records","Count-oriented management overview"],"verified_test_evidence":["HISTORICAL_PASS: prior product/runtime evidence remains historical.","HISTORICAL_PASS: source portfolio package validation report was not re-run against the external repo."],"internal_evidence":[{"visibility":"INTERNAL","status":crm_evidence["status"],"basis":crm_evidence.get("basis"),"scope":crm_evidence.get("scope"),"references":crm_evidence.get("references",[])},{"visibility":"INTERNAL","status":"NOT_VERIFIED","scope":"PAIPS-002 did not independently open the CRM deployment or perform live CRM mutations."}],"evidence_references":[{"label":"Owner-maintained product manifest","artifact":"projects/sme-salesflow-crm/project_manifest.json","supports":"Product scope, benefits, technology and evidence boundaries","status":"HISTORICAL_PASS"},{"label":"Commercial case study","artifact":"projects/sme-salesflow-crm/CRM-Commercial-Case-Study.md","supports":"Synthetic-data scope, features, technical design and limitations","status":"HISTORICAL_PASS"},{"label":"Commercial readiness report","artifact":"projects/sme-salesflow-crm/reports/commercial-readiness-report.md","supports":"Open client-delivery blockers and release boundaries","status":"HISTORICAL_PASS"},{"label":"Authentic CRM screenshot gallery","artifact":"projects/sme-salesflow-crm/assets/02-01-crm-overview.png","supports":"Demonstration overview UI; synthetic records","status":"HISTORICAL_PASS"},{"label":"Current Owner UAT source records","artifact":"UAT-03-R1 internal evidence (not public export)","supports":"Selected workflow, Won/Lost and dashboard evidence; see internal report","status":crm_evidence["status"],"visibility":"INTERNAL"}],"screenshot_references":["assets/01-product-cover.png","assets/02-01-crm-overview.png","assets/03-04-leads.png","assets/04-05-sales-pipeline.png","assets/05-06-follow-up-tasks.png"],"known_limitations":["Restricted owner-only prototype; not ready for client delivery","Security and external-user access are not accepted","One live Won and one live Lost path have Owner-supplied UAT evidence; negative close, duplicate conversion and concurrency remain NOT_VERIFIED","Repeatable clean-template installation, restore and handover remain NOT_VERIFIED","No measured customer outcomes, testimonials or ROI claims"],"deployment_status":"Restricted owner-only prototype; external deployment not authorized","support_requirements":"Not defined; Owner input required","data_handling_constraints":"Demonstration uses synthetic records; do not use client data without separate authorization","license_information":"Application license not verified from supplied evidence","owner_approved_public_information":["Independent prototype","Synthetic demonstration data","Google Sheets, Google Apps Script, HTML, CSS, JavaScript"],"synthetic_data":True}
    entry=next((p for p in list_projects() if p["project_id"]=="sme-salesflow-crm"),None)
    if not entry:
        entry=register({"project_id":"sme-salesflow-crm","project_name":"SME SalesFlow CRM","project_type":"CRM_APPLICATION","business_problem":profile["customer_problem"],"target_customer":profile["target_market"],"repository_path":str(source),"execution_mode":"STANDARD","lifecycle_stage":"L08_PORTFOLIO_PACKAGING","technical_status":"CURRENT_PASS" if crm_evidence["status"]=="CURRENT_PASS" else "HISTORICAL_PASS","production_status":"NOT_VERIFIED","portfolio_status":"CURRENT_PASS","commercial_status":"CURRENT_PASS","authorization_status":"EXTERNAL_DISABLED","evidence_references":["project_manifest.json","CRM-Commercial-Case-Study.md","reports/commercial-readiness-report.md","reports/owner-final-review.md"],"known_issues":profile["known_limitations"]})
    out=safe_project_dir("sme-salesflow-crm"); out.mkdir(parents=True,exist_ok=True)
    atomic_json(out/"product-profile.json",profile)
    (out/"product-brief.md").write_text(f"# SME SalesFlow CRM — Product brief\n\n## Problem\n{profile['customer_problem']}\n\n## Target users\n{profile['target_market']}\n\n## Value\n{profile['business_benefits'][0]}\n\n## MVP scope\n"+"\n".join("- "+x for x in profile["verified_features"])+"\n\n## Non-goals\nNo customer deployment, external-user security acceptance, automated ingestion, predictive forecasting, or measured outcome is claimed.\n",encoding="utf-8")
    rr=route("CRM_APPLICATION"); atomic_json(out/"route.json",rr)
    (out/"master-execution-prompt.md").write_text(contract(entry,rr),encoding="utf-8")
    issues=[{"severity":"P1","status":"OPEN","summary":"Security and external-user access remain unaccepted."},{"severity":"P1","status":"OPEN","summary":"Repeatable clean-template installation, restore and client handover remain unverified."}]
    qa={"status":"CURRENT_PASS","scope":"PAIPS registration, routing, prompt generation and draft-package workflow.","crm_selected_workflow_evidence":crm_evidence,"crm_independent_runtime_reexecution":"NOT_VERIFIED","historical_evidence":"HISTORICAL_PASS","negative_or_security_checks":"NOT_VERIFIED","issues":issues,"release_blocking":"CRM client delivery remains blocked by unresolved security/access, installation, restore and handover P1 gates."}
    atomic_json(out/"quality-evidence.json",qa)
    control_evidence={"build_artifacts":{"status":"HISTORICAL_PASS","evidence":"Existing source package/reports; not rebuilt by PAIPS-002"},"data_protection":{"status":"HISTORICAL_PASS","evidence":"Synthetic demonstration records documented"},"security":{"status":"DEFERRED","evidence":"External-user/security acceptance open"},"deployment_procedure":{"status":"DEFERRED","evidence":"Client-specific deployment and authorization remain open"}}
    assessment=production({"issues":issues,"evidence_statuses":{"selected UAT workflows":crm_evidence["status"],"PAIPS independent CRM runtime": "NOT_VERIFIED","historic project evidence":"HISTORICAL_PASS"},"controls":control_evidence})
    controls_text="\n".join(f"- {k.replace('_',' ').title()}: {v['status']}" for k,v in assessment["controls"].items())
    scope_text="\n".join(f"- {k.replace('_',' ').title()}: {v}" for k,v in crm_evidence.get("scope",{}).items()) or "- UAT evidence: NOT_VERIFIED"
    (out/"production-readiness.md").write_text("# SME SalesFlow CRM — production readiness\n\nAssessment: **FAIL for client delivery** because relevant P1 issues remain unresolved. Selected current UAT evidence is owner-supplied and has not been independently re-executed by PAIPS-002.\n\n## Operations and release controls\n"+controls_text+"\n\n## UAT evidence scope\n"+scope_text+"\n\n- CRM direct runtime access in PAIPS-002: NOT_VERIFIED\n- Negative close, duplicate conversion, concurrency and independent-user tests: NOT_VERIFIED\n- Historical product evidence: HISTORICAL_PASS\n- External deployment authorization: DISABLED\n- Open P1 blockers: security/access, clean installation, restore and handover\n",encoding="utf-8")
    dest, files=package(out/"product-profile.json","sme-salesflow-crm")
    current=get_project("sme-salesflow-crm")
    evidence=list(dict.fromkeys(current["evidence_references"]+["project_manifest.json","reports/uat-03/test-results.json","reports/uat-03/execution-checkpoints.json","docs/client-delivery/won-lost-live-report.md","projects/sme-salesflow-crm/product-brief.md","projects/sme-salesflow-crm/quality-evidence.json","projects/sme-salesflow-crm/production-readiness.md","projects/sme-salesflow-crm/commercial/public-evidence-manifest.json"]))
    known=list(dict.fromkeys(profile["known_limitations"]+["Conflicting source documents report different Upwork publication states; PAIPS makes no publication-status claim."]))
    update_project("sme-salesflow-crm",{"execution_mode":"STANDARD","technical_status":"CURRENT_PASS" if crm_evidence["status"]=="CURRENT_PASS" else "HISTORICAL_PASS","portfolio_status":"CURRENT_PASS","commercial_status":"CURRENT_PASS","production_status":"FAIL","evidence_references":evidence,"known_issues":known})
    report={"pilot":"SME SalesFlow CRM","source_repository":str(source),"source_access":"READ_ONLY","crm_evidence_source":str(crm_source),"registration":"CURRENT_PASS","routing":rr["execution_mode"],"studio_workflow":"CURRENT_PASS","crm_selected_workflows":crm_evidence,"crm_independent_runtime_reexecution":"NOT_VERIFIED","production_assessment":"FAIL for client delivery due open P1; external deployment disabled","source_publication_status":"NOT_VERIFIED: conflicting source documents; no marketplace action by PAIPS-002","generated_files":[str(p) for p in sorted(out.rglob("*")) if p.is_file()],"commercial_artifacts":[str(dest/f) for f in files],"synthetic_data":True,"external_actions_performed":False}
    atomic_json(ROOT/"reports"/"PAIPS-002-PILOT-EVIDENCE.json",report)
    return report

def main(argv=None):
    parser=argparse.ArgumentParser(prog="python -m studio",description="Personal AI Product Studio local-first CLI")
    parser.add_argument("--version",action="version",version=__version__)
    sub=parser.add_subparsers(dest="command",required=True)
    sub.add_parser("doctor",help="Check local runtime, registry and integration availability")
    ws=sub.add_parser("workspace",help="Diagnose or reconfigure linked local repository paths"); wss=ws.add_subparsers(dest="workspace_cmd",required=True); wss.add_parser("diagnose"); wsc=wss.add_parser("configure"); wsc.add_argument("--crm",type=Path); wsc.add_argument("--prod-portfolio",type=Path)
    sub.add_parser("frameworks",help="List framework retrieval and activation status")
    sub.add_parser("agents",help="List curated specialist roles")
    est=sub.add_parser("estimate",help="Evidence-labelled local project estimation and execution analytics"); ests=est.add_subparsers(dest="estimate_cmd",required=True)
    ests.add_parser("init",help="Initialize estimation state without changing project lifecycle")
    ef=ests.add_parser("forecast",help="Create a PERT forecast from a JSON WBS"); ef.add_argument("--input",required=True,type=Path); ef.add_argument("--history",type=Path)
    er=ests.add_parser("record",help="Record actuals as an immutable revision"); er.add_argument("--forecast",required=True,type=Path); er.add_argument("--input",required=True,type=Path)
    ec=ests.add_parser("recalibrate",help="Append a re-estimation record against an existing forecast"); ec.add_argument("--forecast-id",required=True); ec.add_argument("--input",required=True,type=Path)
    ep=ests.add_parser("report",help="Print a forecast or revision JSON"); ep.add_argument("--forecast-id",required=True)
    ests.add_parser("history",help="List saved forecasts")
    p=sub.add_parser("projects"); ps=p.add_subparsers(dest="projects_cmd",required=True); ps.add_parser("list"); pr=ps.add_parser("register"); pr.add_argument("--id",required=True); pr.add_argument("--name",required=True); pr.add_argument("--type",required=True,choices=sorted(TYPES)); pr.add_argument("--problem",required=True); pr.add_argument("--repository",required=True); pr.add_argument("--customer",default=""); st=ps.add_parser("status"); st.add_argument("project_id"); st.add_argument("--stage",choices=[f"L{i:02d}_{n}" for i,n in enumerate(["MARKET_INTELLIGENCE","OPPORTUNITY_SELECTION","PRODUCT_DEFINITION","SOLUTION_ARCHITECTURE","IMPLEMENTATION","QUALITY_ASSURANCE","PRODUCTION_READINESS","PORTFOLIO_PACKAGING","COMMERCIALIZATION","CLIENT_DELIVERY"],1)]); st.add_argument("--technical",choices=sorted(STATUSES)); st.add_argument("--production",choices=sorted(STATUSES)); st.add_argument("--portfolio",choices=sorted(STATUSES)); st.add_argument("--commercial",choices=sorted(STATUSES))
    ro=sub.add_parser("route"); ro.add_argument("project_type",choices=sorted(TYPES)); ro.add_argument("--risk",default="normal")
    co=sub.add_parser("contract"); co.add_argument("project_id")
    pro=sub.add_parser("production"); pro.add_argument("evidence_json",type=Path); pro.add_argument("--output",type=Path)
    po=sub.add_parser("portfolio"); po.add_argument("profile_json",type=Path); po.add_argument("--project-id",required=True)
    cm=sub.add_parser("commercial"); cm.add_argument("profile_json",type=Path); cm.add_argument("--project-id",required=True)
    vs=sub.add_parser("visuals",help="Build and validate local portfolio visual candidates"); vss=vs.add_subparsers(dest="visuals_cmd",required=True); vb=vss.add_parser("build"); vb.add_argument("contract_json",type=Path); vb.add_argument("--style",choices=["contract","v1","v2","v3","all"],default="contract"); vv=vss.add_parser("verify"); vv.add_argument("output_dir",type=Path); vp=vss.add_parser("package"); vp.add_argument("output_dir",type=Path); vi=vss.add_parser("init",help="Create a new project-neutral Visual Contract with the accepted commercial default"); vi.add_argument("project_id"); vi.add_argument("--title",required=True); vi.add_argument("--output",type=Path); vpr=vss.add_parser("presets",help="List supported presets, default, and capability operations")
    vd=sub.add_parser("video",help="Build and verify local introduction videos"); vds=vd.add_subparsers(dest="video_cmd",required=True); vbv=vds.add_parser("build"); vbv.add_argument("project"); vbv.add_argument("--preview",action="store_true"); vbv.add_argument("--final",action="store_true"); vvv=vds.add_parser("verify"); vvv.add_argument("project")
    ai=sub.add_parser("copilot",help="Run the local synthetic SME Business Copilot vertical slice"); ais=ai.add_subparsers(dest="copilot_cmd",required=True)
    ais.add_parser("init",help="Initialize the synthetic demo workspace and local knowledge index")
    ais.add_parser("ingest",help="Ingest supported workspace documents into the persistent FTS5 index")
    ask=ais.add_parser("ask",help="Ask the read-only local copilot"); ask.add_argument("question"); ask.add_argument("--model-mode",choices=["deterministic","ollama"],default="deterministic"); ask.add_argument("--model")
    app=ais.add_parser("app",help="Serve the local browser interface"); app.add_argument("--host",default="127.0.0.1"); app.add_argument("--port",type=int,default=8765); app.add_argument("--model-mode",choices=["deterministic","ollama"],default="deterministic"); app.add_argument("--model")
    evaluate=ais.add_parser("evaluate",help="Run the 30-case independent golden evaluation"); evaluate.add_argument("--model-mode",choices=["deterministic","ollama"],default="deterministic"); evaluate.add_argument("--model")
    review_package=ais.add_parser("review-package",help="Build deterministic v1 or real-model v2 semantic review package"); review_package.add_argument("--model-mode",choices=["deterministic","ollama"],default="deterministic"); review_package.add_argument("--model")
    review_import=ais.add_parser("review-import",help="Import completed independent human semantic decisions")
    review_import.add_argument("path",type=Path)
    bizcfg=ais.add_parser("business-config",help="Inspect approved HR-003 configuration resolved for a synthetic workspace")
    bizcfg.add_argument("--workspace",required=True,choices=["b2b-consulting","insurance"]); bizcfg.add_argument("--as-of",default="2026-12-10"); bizcfg.add_argument("--config-path",type=Path)
    bizkpis=ais.add_parser("business-kpis",help="List approved executable KPI definitions")
    bizkpis.add_argument("--workspace",required=True,choices=["b2b-consulting","insurance"]); bizkpis.add_argument("--as-of",default="2026-12-10")
    bizcalc=ais.add_parser("business-calculate",help="Run one deterministic synthetic KPI")
    bizcalc.add_argument("kpi_id"); bizcalc.add_argument("--workspace",required=True,choices=["b2b-consulting","insurance"]); bizcalc.add_argument("--as-of",default="2026-12-10")
    bizcalc.add_argument("--period-start"); bizcalc.add_argument("--period-end"); bizcalc.add_argument("--cohort-start"); bizcalc.add_argument("--cohort-end"); bizcalc.add_argument("--config-path",type=Path)
    bizdata=ais.add_parser("business-validate-data",help="Validate and inspect mapped synthetic business data")
    bizdata.add_argument("--workspace",required=True,choices=["b2b-consulting","insurance"])
    bizrules=ais.add_parser("business-rules",help="List approved business rules")
    bizrules.add_argument("--workspace",required=True,choices=["b2b-consulting","insurance"]); bizrules.add_argument("--as-of",default="2026-12-10")
    bizrule=ais.add_parser("business-rule",help="Evaluate a read-only declarative business rule")
    bizrule.add_argument("rule_id"); bizrule.add_argument("--workspace",required=True,choices=["b2b-consulting","insurance"]); bizrule.add_argument("--as-of",default="2026-12-10"); bizrule.add_argument("--stage"); bizrule.add_argument("--config-path",type=Path)
    bizquery=ais.add_parser("business-query",help="Run knowledge-only, data-only, or integrated business reasoning")
    bizquery.add_argument("question"); bizquery.add_argument("--workspace",required=True,choices=["b2b-consulting","insurance"]); bizquery.add_argument("--as-of",default="2026-12-10")
    bizquery.add_argument("--route",choices=["AUTO","KNOWLEDGE_ONLY","DATA_ONLY","INTEGRATED"],default="AUTO"); bizquery.add_argument("--kpi",default="functional.open_pipeline_value"); bizquery.add_argument("--config-path",type=Path)
    bizquery.add_argument("--model-mode",choices=["deterministic","ollama"],default="deterministic"); bizquery.add_argument("--model")
    ais.add_parser("rag-init",help="Initialize two isolated synthetic workspaces for HR-002 Advanced RAG")
    ais.add_parser("rag-demo",help="Run cross-workspace and policy-version synthetic RAG checks")
    ais.add_parser("rag-evaluate",help="Run the fixed 60-case HR-002 lexical evaluation")
    rag_ask=ais.add_parser("rag-ask",help="Ask the workspace-scoped Advanced RAG service")
    rag_ask.add_argument("question"); rag_ask.add_argument("--workspace-id",required=True,choices=["b2b-consulting","insurance"])
    rag_ask.add_argument("--as-of",default="2026-12-10"); rag_ask.add_argument("--industry",choices=["B2B Consulting","Insurance"])
    rag_ask.add_argument("--department",default="Sales"); rag_ask.add_argument("--workflow",default="sales-follow-up")
    rag_ask.add_argument("--retrieval-mode",choices=["lexical","semantic","hybrid"],default="lexical")
    rag_ask.add_argument("--model-mode",choices=["deterministic","ollama"],default="deterministic"); rag_ask.add_argument("--model")
    emb=ais.add_parser("rag-embedding-status",help="Check an explicitly named local Ollama embedding model")
    emb.add_argument("--model-id",default="bge-m3:latest")
    emb_index=ais.add_parser("rag-index-embeddings",help="Build a workspace embedding index using an installed local model")
    emb_index.add_argument("--workspace-id",required=True,choices=["b2b-consulting","insurance"]); emb_index.add_argument("--model-id",required=True)
    ais.add_parser("trace",help="Show the latest structured execution trace")
    ms=ais.add_parser("model-status",help="Check explicitly configured local Ollama availability"); ms.add_argument("--model")
    ais.add_parser("tools",help="Show typed, read-only Runtime Harness tool definitions")
    sub.add_parser("pilot",help="Run a read-only-source synthetic/evidence-backed pilot")
    sub.add_parser("codex-acceptance",help="Run the isolated standalone real Codex executor acceptance fixture")
    for command, help_text in [("status","Show canonical workflow state"),("next","Show next authorized local work item"),("handoff","Generate a sanitized ChatGPT handoff"),("run","Run one explicitly selected local work item"),("resume","Resume by revalidating the latest interrupted run")]:
        item=sub.add_parser(command,help=help_text); item.add_argument("project_id")
        if command=="handoff": item.add_argument("--copy",action="store_true")
        if command=="run": item.add_argument("--executor",choices=["manual","codex"],default="manual")
    sub.add_parser("verify",help="Run Studio integrity verification")
    a=parser.parse_args(argv)
    try:
        if a.command=="doctor":
            registry=load_json(ROOT/"projects"/"registry.json",{"schema_version":1,"projects":[]}); print(json.dumps({"python":sys.version.split()[0],"studio":__version__,"registry_projects":len(registry["projects"]),"external_enabled":False,"upstreams":"NOT_RETRIEVED_NETWORK_BLOCKED"},indent=2)); return 0
        if a.command=="workspace":
            result=diagnose_workspace() if a.workspace_cmd=="diagnose" else configure_workspace(a.crm,a.prod_portfolio)
            print(json.dumps(result,indent=2,ensure_ascii=False)); return 0 if result["status"]=="CURRENT_PASS" else 1
        if a.command=="frameworks": print(json.dumps({"integrations":integration_status(),"external_enabled":False},indent=2,ensure_ascii=False)); return 0
        if a.command=="agents": print((ROOT/"agents"/"catalog.json").read_text(encoding="utf-8")); return 0
        if a.command=="estimate":
            from . import estimation
            state=estimation.BASE; state.mkdir(parents=True,exist_ok=True)
            if a.estimate_cmd=="init":
                result={"status":"CURRENT_PASS","state_directory":str(state),"external_enabled":False,"project_lifecycle_changed":False}
            elif a.estimate_cmd=="forecast":
                result=estimation.forecast(json.loads(a.input.read_text(encoding="utf-8-sig")),a.history); result["path"]=str(estimation.save_forecast(result))
            elif a.estimate_cmd in {"record","recalibrate"}:
                path=a.forecast if a.estimate_cmd=="record" else estimation.forecast_path(a.forecast_id)
                out,revision=estimation.record_actual(path,json.loads(a.input.read_text(encoding="utf-8-sig"))); result={"status":"CURRENT_PASS","revision":revision,"path":str(out)}
            elif a.estimate_cmd=="history": result={"forecasts":estimation.history()}
            else:
                candidate=estimation.forecast_path(a.forecast_id)
                if not candidate.is_file(): raise ValueError("forecast not found")
                result=load_json(candidate,{})
            print(json.dumps(result,indent=2,ensure_ascii=False)); return 0
        if a.command=="projects":
            if a.projects_cmd=="list": print(json.dumps(list_projects(),indent=2,ensure_ascii=False)); return 0
            if a.projects_cmd=="register": print(json.dumps(register({"project_id":a.id,"project_name":a.name,"project_type":a.type,"business_problem":a.problem,"repository_path":a.repository,"target_customer":a.customer}),indent=2,ensure_ascii=False)); return 0
            entry=get_project(a.project_id)
            for key in ["stage","technical","production","portfolio","commercial"]:
                val=getattr(a,key,None)
                if val is not None: entry[{"stage":"lifecycle_stage","technical":"technical_status","production":"production_status","portfolio":"portfolio_status","commercial":"commercial_status"}[key]]=val
            if any(getattr(a,k,None) is not None for k in ["stage","technical","production","portfolio","commercial"]):
                entry["updated_at"]=now()
                items=list_projects(); [items.__setitem__(i,entry) for i,p in enumerate(items) if p["project_id"]==a.project_id]; atomic_json(ROOT/"projects"/"registry.json",{"schema_version":1,"projects":items})
            print(json.dumps(entry,indent=2,ensure_ascii=False)); return 0
        if a.command=="route": print(json.dumps(route(a.project_type,a.risk),indent=2)); return 0
        if a.command=="contract":
            pr=get_project(a.project_id); rr=route(pr["project_type"]); dest=safe_project_dir(a.project_id); dest.mkdir(parents=True,exist_ok=True); path=dest/"master-execution-prompt.md"; path.write_text(contract(pr,rr),encoding="utf-8"); print(path); return 0
        if a.command=="production":
            result=production(json.loads(a.evidence_json.read_text(encoding="utf-8"))); out=json.dumps(result,indent=2); (a.output.write_text(out+"\n",encoding="utf-8") if a.output else print(out)); return 2 if result["blockers"] else 0
        if a.command in {"portfolio","commercial"}:
            dest,files=package(a.profile_json,a.project_id); print(json.dumps({"directory":str(dest),"files":files,"publication":"DRAFT_ONLY"},indent=2)); return 0
        if a.command=="visuals":
            if a.visuals_cmd=="presets":
                presets=load_json(ROOT/"configuration"/"visuals"/"style-presets.json",{})
                print(json.dumps({"capability":capability_descriptor(),"presets":presets},indent=2,ensure_ascii=False)); return 0
            if a.visuals_cmd=="init":
                path=initialize_visual_contract(a.project_id,a.title,a.output); print(json.dumps({"contract":str(path),"style_profile":"clean-whiteboard-illustration-v3","registered_project_unchanged":True,"publication_authorized":False},indent=2)); return 0
            if a.visuals_cmd=="build":
                if a.style!="contract":
                    result=build_visual_styles(a.contract_json,a.style); print(json.dumps(result,indent=2,ensure_ascii=False)); return 0 if all(x["status"]=="CURRENT_PASS" for x in result["results"]) else 1
                dest,manifest=build_visuals(a.contract_json); print(json.dumps({"directory":str(dest),"assets":len(manifest["assets"]),"publication_authorized":False},indent=2)); return 0
            if a.visuals_cmd=="verify":
                result=verify_visuals(a.output_dir); print(json.dumps(result,indent=2)); return 0 if result["status"]=="CURRENT_PASS" else 1
            if a.visuals_cmd=="package":
                path,digest=package_visuals(a.output_dir); extra=sorted(path.parent.glob("*.zip")); print(json.dumps({"path":str(path),"sha256":digest,"packages":[{"path":str(x),"sha256":__import__("hashlib").sha256(x.read_bytes()).hexdigest()} for x in extra]},indent=2)); return 0
        if a.command=="video":
            from .video import main as video_main
            if a.video_cmd=="build":
                if a.preview == a.final: raise ValueError("choose exactly one of --preview or --final")
                args=["build",a.project,"--preview" if a.preview else "--final"]
            else: args=["verify",a.project]
            return video_main(args)
        if a.command=="copilot":
            from . import copilot
            from .ai_harness import TOOL_DEFINITIONS, OllamaLocalAdapter
            if a.copilot_cmd in {"business-config","business-kpis","business-calculate","business-validate-data","business-rules","business-rule","business-query"}:
                from . import business_engine as engine
                if a.copilot_cmd=="business-config":
                    resolved,source=engine.load_configuration(a.workspace,a.as_of,a.config_path)
                    result={"status":"CURRENT_PASS","resolved_configuration":resolved,"source":source,"synthetic_fixture":True,"external_enabled":False}
                elif a.copilot_cmd=="business-kpis":
                    result={"status":"CURRENT_PASS","workspace_id":a.workspace,"definitions":engine.list_kpis(a.workspace,a.as_of),"count":len(engine.list_kpis(a.workspace,a.as_of)),"external_enabled":False}
                elif a.copilot_cmd=="business-calculate":
                    result=engine.calculate_kpi(a.workspace,a.kpi_id,as_of=a.as_of,period_start=a.period_start,period_end=a.period_end,cohort_start=a.cohort_start,cohort_end=a.cohort_end,config_path=a.config_path)
                elif a.copilot_cmd=="business-validate-data":
                    dataset,provenance=engine.load_dataset(a.workspace)
                    result={"status":"CURRENT_PASS","workspace_id":a.workspace,"sensitivity":"SYNTHETIC_ONLY","entity_counts":{k:len(v) for k,v in dataset.items()},"data_provenance":provenance,"external_enabled":False}
                elif a.copilot_cmd=="business-rules":
                    result={"status":"CURRENT_PASS","workspace_id":a.workspace,"rules":engine.list_rules(a.workspace,a.as_of),"external_enabled":False}
                elif a.copilot_cmd=="business-rule":
                    result=engine.evaluate_rule(a.workspace,a.rule_id,as_of=a.as_of,stage=a.stage,config_path=a.config_path)
                else:
                    result=engine.business_query(a.workspace,a.question,as_of=a.as_of,route=a.route,kpi_id=a.kpi,config_path=a.config_path,model_mode=a.model_mode,model_name=a.model)
            elif a.copilot_cmd=="init": result=copilot.initialize()
            elif a.copilot_cmd=="ingest":
                copilot.initialize(); index=copilot.KnowledgeIndex(copilot.DATABASE,copilot.WORKSPACE); result={"status":"CURRENT_PASS","documents":index.ingest_directory(copilot.WORKSPACE/"documents"),"retrieval":"SQLite FTS5 lexical; no embeddings"}
            elif a.copilot_cmd=="ask": result=copilot.run(a.question,model_mode=a.model_mode,model_name=a.model)
            elif a.copilot_cmd=="app": copilot.serve(a.host,a.port,a.model_mode,a.model); return 0
            elif a.copilot_cmd=="evaluate": result=copilot.run_evaluation(a.model_mode,a.model)
            elif a.copilot_cmd=="review-package":
                from .evaluation import build_semantic_review_package
                result=build_semantic_review_package(a.model_mode,a.model)
            elif a.copilot_cmd=="review-import":
                from .evaluation import import_semantic_review
                result=import_semantic_review(a.path)
            elif a.copilot_cmd in {"rag-init","rag-demo","rag-evaluate","rag-ask","rag-embedding-status","rag-index-embeddings"}:
                from . import rag_demo
                from .advanced_rag import AdvancedKnowledgeIndex, RetrievalContext, OllamaEmbeddingProvider, run_advanced_rag
                if a.copilot_cmd=="rag-init": result=rag_demo.initialize_demo()
                elif a.copilot_cmd=="rag-demo": result=rag_demo.run_demo()
                elif a.copilot_cmd=="rag-evaluate": result=rag_demo.evaluate_lexical()
                elif a.copilot_cmd=="rag-embedding-status": result=rag_demo.embedding_preflight(a.model_id)
                elif a.copilot_cmd=="rag-index-embeddings":
                    rag_demo.initialize_demo(); provider=OllamaEmbeddingProvider(a.model_id)
                    result=AdvancedKnowledgeIndex(rag_demo.DATABASE,rag_demo.ADVANCED_ROOT).index_embeddings(a.workspace_id,provider)
                else:
                    rag_demo.initialize_demo(); context=RetrievalContext(a.workspace_id,(a.workspace_id,),a.as_of,a.industry,a.department,a.workflow)
                    provider=OllamaEmbeddingProvider(a.model) if a.model else None
                    result=run_advanced_rag(AdvancedKnowledgeIndex(rag_demo.DATABASE,rag_demo.ADVANCED_ROOT),a.question,context,mode=a.retrieval_mode,provider=provider,model_mode=a.model_mode,model_name=a.model)
            elif a.copilot_cmd=="trace": result=copilot.inspect_latest_trace()
            elif a.copilot_cmd=="model-status":
                if not a.model: raise ValueError("provide an explicit local model name with --model; external inference is disabled")
                result=OllamaLocalAdapter(a.model).available()
            else: result={"tools":[vars(v) for v in TOOL_DEFINITIONS.values()],"external_enabled":False}
            print(json.dumps(result,indent=2,ensure_ascii=(a.copilot_cmd=="business-query"))); return 0 if result.get("status") not in {"FAIL","ERROR"} else 1
        if a.command=="pilot": print(json.dumps(pilot(),indent=2,ensure_ascii=False)); return 0
        if a.command=="codex-acceptance":
            from .codex_acceptance import run_acceptance
            result=run_acceptance();print(json.dumps(result,indent=2,ensure_ascii=False));return 0 if result.get("verified") else (2 if result.get("status")=="ALREADY_ACCEPTED" else 1)
        if a.command in {"status","next","handoff","run","resume"}:
            if a.project_id=="sme-salesflow-crm": initialize_crm_state()
            state=get_state(a.project_id)
            if a.command=="status": print(json.dumps(state,indent=2,ensure_ascii=False)); return 0
            if a.command=="next":
                item=select_next(state); print(json.dumps(item if item else {"status":"NO_AUTHORIZED_WORK","external_enabled":False},indent=2,ensure_ascii=False)); return 0 if item else 1
            if a.command=="handoff":
                md,json_path=generate_handoff(a.project_id)
                copied=clipboard_copy(md) if a.copy else False
                print(json.dumps({"markdown":str(md),"json":str(json_path),"clipboard_copied":copied,"fallback":"Generated Markdown retained; paste or attach it manually." if a.copy and not copied else None},indent=2)); return 0
            if a.command=="run": print(json.dumps(run_work_item(a.project_id,a.executor),indent=2)); return 0
            if a.command=="resume":
                run_dir=ROOT/"projects"/a.project_id/"runs"; interrupted=[]
                for path in sorted(run_dir.glob("*.json")) if run_dir.exists() else []:
                    item=load_json(path,{})
                    if item.get("status")=="INTERRUPTED": interrupted.append(item)
                if not interrupted: print(json.dumps({"status":"NO_INTERRUPTED_RUN","verified":False},indent=2)); return 1
                latest=interrupted[-1]; current=get_state(a.project_id)
                work=next((w for w in current["work_items"] if w["id"]==latest.get("work_item_id")),None)
                same_source=latest.get("source_revision")==current.get("source_revision")
                by_id={w["id"]:w for w in current["work_items"]}
                dependencies_ok=bool(work) and all(by_id[d]["status"]=="ACCEPTED" for d in work.get("dependencies",[]))
                eligible=bool(work) and same_source and work.get("authorization_class")=="LOCAL_ONLY" and dependencies_ok
                if eligible:
                    from .workflow import update_state
                    update_state(a.project_id,lambda s: (next(w for w in s["work_items"] if w["id"]==work["id"]).__setitem__("status","PENDING") or s),expected_revision=current["revision"])
                result={"status":"RESUME_REVALIDATED" if eligible else "RESUME_BLOCKED_REVALIDATION","prior_run":latest["run_id"],"work_item_exists":bool(work),"source_revision_unchanged":same_source,"dependencies_satisfied":dependencies_ok,"next_action":"Work item requeued after state and authorization revalidation; run explicitly to continue."}
                print(json.dumps(result,indent=2)); return 0 if eligible else 2
        if a.command=="verify":
            active_policy=load_json(ROOT/"configuration"/"studio.json",{})
            workspace_report=diagnose_workspace()
            checks={"registry_readable":isinstance(list_projects(),list),"route_crm_standard":route("CRM_APPLICATION")["execution_mode"]=="STANDARD","route_automation_fast":route("PYTHON_AUTOMATION")["execution_mode"]=="FAST_TRACK","external_actions_disabled":route("SAAS_PRODUCT")["authorization_constraints"]["external_enabled"] is False,"read_only_preflight_disabled":active_policy.get("capabilities",{}).get("READ_ONLY_PREFLIGHT") is False,"private_data_exception_disabled":active_policy.get("private_data_read_exception") is False,"agent_catalog_exists":(ROOT/"agents"/"catalog.json").exists(),"pilot_artifacts_complete":all((ROOT/"projects"/"sme-salesflow-crm"/"commercial"/n).exists() for n in __import__("studio.portfolio",fromlist=["REQUIRED"]).REQUIRED),"registry_has_pilot":any(p["project_id"]=="sme-salesflow-crm" for p in list_projects()),"framework_manifest_readable":isinstance(load_json(ROOT/"upstream"/"upstream-lock.json",{}).get("integrations"),list),"framework_fallbacks_verified":all(x["fallback_verified"] for x in integration_status()),"workspace_paths_valid":workspace_report["status"]=="CURRENT_PASS","no_external_enablement":active_policy.get("external_enabled") is False}
            print(json.dumps(checks,indent=2)); return 0 if all(checks.values()) else 1
    except (ValueError, OSError, json.JSONDecodeError, PermissionError, RuntimeError, TimeoutError, InterruptedError) as e:
        print(f"error: {e}",file=sys.stderr); return 2
    return 0
