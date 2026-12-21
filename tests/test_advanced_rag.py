import tempfile
import unittest
from pathlib import Path

from studio.advanced_rag import (
    AdvancedKnowledgeIndex, Evidence, DocumentMetadata, RetrievalContext,
    WorkspaceContextError, PolicyConflictError, SemanticUnavailableError,
    OllamaEmbeddingProvider, reciprocal_rank_fusion, run_advanced_rag,
    structured_evidence_facts, validate_multi_entity_grounding,
    normalize_single_fact_answer,
)


class AdvancedRagTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.root=Path(self.temp.name)
        self.db=self.root/'state'/'advanced.sqlite3'; self.knowledge=self.root/'knowledge'
        self.index=AdvancedKnowledgeIndex(self.db,self.knowledge)
        self.a=self.knowledge/'b2b-consulting'; self.b=self.knowledge/'insurance'
        self.index.register_workspace('b2b-consulting',self.a,industry='B2B Consulting',department='Sales')
        self.index.register_workspace('insurance',self.b,industry='Insurance',department='Sales')

    def tearDown(self): self.temp.cleanup()

    def _ingest(self, workspace, source, content, *, start='2026-01-01', end=None, approval='APPROVED', policy='sales-follow-up'):
        root=self.a if workspace=='b2b-consulting' else self.b
        path=root/'documents'/source; path.parent.mkdir(parents=True,exist_ok=True); path.write_text(content,encoding='utf-8')
        return self.index.ingest(path,workspace_id=workspace,document_type='policy',effective_from=start,effective_to=end,approval_status=approval,policy_key=policy,workflow='sales-follow-up')

    def test_required_context_and_allowlist_fail_closed(self):
        for context in [
            RetrievalContext('',('b2b-consulting',),'2026-01-01'),
            RetrievalContext('b2b-consulting',(),'2026-01-01'),
            RetrievalContext('insurance',('b2b-consulting',),'2026-01-01'),
            RetrievalContext('b2b-consulting',('b2b-consulting',),'bad-date'),
        ]:
            with self.assertRaises(WorkspaceContextError): self.index.search('follow-up policy',context)

    def test_workspace_fts_isolation_same_engine(self):
        self._ingest('b2b-consulting','documents/policy.md','B2B Qualified follow up every 2 calendar days.')
        self._ingest('insurance','documents/policy.md','Insurance Qualified follow up every 5 calendar days.')
        a=self.index.search('Qualified follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01'))
        b=self.index.search('Qualified follow up',RetrievalContext('insurance',('insurance',),'2026-06-01'))
        self.assertEqual(len(a),1); self.assertEqual(len(b),1)
        self.assertIn('every 2',a[0].text); self.assertIn('every 5',b[0].text)
        self.assertNotEqual(a[0].metadata.workspace_id,b[0].metadata.workspace_id)

    def test_business_synonym_coverage_ranks_policy_over_generic_stage_document(self):
        self._ingest('b2b-consulting','pipeline.md','Qualified, Proposal, and Negotiation are open sales stages.',policy=None)
        self._ingest('b2b-consulting','follow-up.md','Qualified opportunities: follow up every 2 calendar days. Proposal opportunities: follow up every 7 calendar days. Negotiation opportunities: follow up every 9 calendar days.',policy='sales-follow-up')
        hits=self.index.search('Which intervals apply to Qualified Proposal and Negotiation?',RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01'),top_k=2)
        self.assertEqual(hits[0].metadata.source,'documents/follow-up.md')
        self.assertIn('every 2 calendar days',hits[0].text)
        contact_hits=self.index.search('When should a salesperson next contact a Qualified opportunity?',RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01'),top_k=2)
        self.assertEqual(contact_hits[0].metadata.source,'documents/follow-up.md')

    def test_versioning_keeps_historical_and_current_effective_documents(self):
        first=self._ingest('b2b-consulting','documents/policy.md','Qualified follow up every 2 days.',start='2025-01-01',end='2026-01-01')
        second=self._ingest('b2b-consulting','documents/policy.md','Qualified follow up every 4 days.',start='2026-01-01')
        self.assertEqual((first['document_version'],second['document_version']),(1,2))
        old=self.index.search('Qualified follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2025-06-01'))
        current=self.index.search('Qualified follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01'))
        self.assertEqual(old[0].metadata.document_version,1); self.assertIn('every 2',old[0].text)
        self.assertEqual(current[0].metadata.document_version,2); self.assertIn('every 4',current[0].text)

    def test_overlapping_approved_policy_versions_raise_conflict(self):
        self._ingest('b2b-consulting','documents/policy-a.md','Qualified follow up every 2 days.',policy='follow-up')
        self._ingest('b2b-consulting','documents/policy-b.md','Qualified follow up every 7 days.',policy='follow-up')
        with self.assertRaises(PolicyConflictError): self.index.search('Qualified follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01'))

    def test_draft_and_future_effective_documents_excluded(self):
        self._ingest('b2b-consulting','documents/draft.md','Qualified draft follow up every 1 day.',approval='DRAFT')
        self._ingest('b2b-consulting','documents/future.md','Qualified future follow up every 8 days.',start='2027-01-01',policy='future-policy')
        self.assertEqual(self.index.search('Qualified draft follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01')),[])
        self.assertEqual(self.index.search('Qualified future follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01')),[])
        self.assertTrue(self.index.search('Qualified future follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2027-06-01')))

    def test_idempotent_ingest_and_metadata_change_creates_version(self):
        first=self._ingest('b2b-consulting','documents/policy.md','Qualified follow up every 2 days.')
        same=self._ingest('b2b-consulting','documents/policy.md','Qualified follow up every 2 days.')
        changed=self._ingest('b2b-consulting','documents/policy.md','Qualified follow up every 2 days.',start='2026-02-01')
        self.assertEqual(first['status'],'INDEXED'); self.assertEqual(same['status'],'UNCHANGED')
        self.assertEqual(changed['document_version'],2)

    def test_document_paths_are_confined_to_registered_workspace(self):
        outside=self.root/'secret.md'; outside.write_text('private')
        with self.assertRaises(PermissionError): self.index.ingest(outside,workspace_id='b2b-consulting',document_type='reference',effective_from='2026-01-01')

    def test_citation_resolution_preserves_workspace_and_version_provenance(self):
        result=self._ingest('b2b-consulting','documents/policy.md','Qualified follow up every 2 days.')
        hit=self.index.search('Qualified follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01'))[0]
        resolved=self.index.resolve('b2b-consulting',hit.metadata.document_id,hit.metadata.chunk_id,allowed_workspace_ids=('b2b-consulting',))
        self.assertEqual(resolved.metadata.document_version,result['document_version'])
        self.assertEqual(resolved.metadata.content_hash,hit.metadata.content_hash)
        self.assertIsNone(self.index.resolve('insurance',hit.metadata.document_id,hit.metadata.chunk_id,allowed_workspace_ids=('insurance',)))

    def test_same_content_blob_deduplicates_within_workspace(self):
        content='Shared synthetic business reference text.'
        self._ingest('b2b-consulting','documents/one.md',content,policy='one')
        self._ingest('b2b-consulting','documents/two.md',content,policy='two')
        import sqlite3
        db=sqlite3.connect(self.db)
        try: self.assertEqual(db.execute('select count(*) from content_blobs where workspace_id=?',('b2b-consulting',)).fetchone()[0],1)
        finally: db.close()

    def test_stale_source_deactivation_removes_persistent_vectors(self):
        import sqlite3
        self._ingest('b2b-consulting','documents/stale.md','Qualified follow up every 2 calendar days.')
        class Provider:
            model_id='fixture-embedding'
            model_version='fixture-v1'
            def available(self): return {'available':True}
            def embed(self,text): return [1.0,0.0]
        self.index.index_embeddings('b2b-consulting',Provider())
        db=sqlite3.connect(self.db)
        try: self.assertEqual(db.execute('select count(*) from embeddings where workspace_id=?',('b2b-consulting',)).fetchone()[0],1)
        finally: db.close()
        stale_path=self.a/'documents'/'documents'/'stale.md'
        stale_path.unlink()
        result=self.index.ingest_directory('b2b-consulting',self.a/'documents',{})
        self.assertTrue(any(item['status']=='DEACTIVATED_STALE_SOURCE' for item in result))
        db=sqlite3.connect(self.db)
        try: self.assertEqual(db.execute('select count(*) from embeddings where workspace_id=?',('b2b-consulting',)).fetchone()[0],0)
        finally: db.close()

    def _policy_hits(self, workspace, question, *, as_of='2025-06-01'):
        return self.index.search_lexical(question,RetrievalContext(workspace,(workspace,),as_of),top_k=5)

    def test_multi_entity_mapping_keeps_distinct_values_units_dates_and_citations(self):
        self._ingest('b2b-consulting','documents/mapped-policy.md',
            'Qualified opportunities: follow up every 2 calendar days. Negotiation opportunities: follow up every 9 calendar days.',
            start='2025-01-01',end='2026-01-01')
        hits=self._policy_hits('b2b-consulting','Qualified Negotiation follow up')
        facts=structured_evidence_facts(hits)
        self.assertEqual([(f['value'],f['unit'],f['effective_from'],f['effective_to']) for f in facts],
                         [('2','calendar days','2025-01-01','2026-01-01'),('9','calendar days','2025-01-01','2026-01-01')])
        cited={(h.metadata.workspace_id,h.metadata.document_id,h.metadata.chunk_id) for h in hits}
        good=validate_multi_entity_grounding('What is the Qualified and Negotiation interval?',
            'Qualified opportunities: 2 calendar days; Negotiation opportunities: 9 calendar days.',facts,cited)
        merged=validate_multi_entity_grounding('What is the Qualified and Negotiation interval?',
            'The Qualified and Negotiation interval is every 9 calendar days.',facts,cited)
        self.assertEqual(good['status'],'CURRENT_PASS'); self.assertEqual(good['facts_checked'],2)
        self.assertEqual(merged['status'],'FAIL')

    def test_single_requested_quantity_requires_entity_value_and_unit(self):
        self._ingest('b2b-consulting','documents/single-policy.md','Qualified opportunities: follow up every 2 calendar days.')
        hits=self._policy_hits('b2b-consulting','Qualified follow up interval',as_of='2026-06-01')
        facts=structured_evidence_facts(hits); cited={(h.metadata.workspace_id,h.metadata.document_id,h.metadata.chunk_id) for h in hits}
        terse=validate_multi_entity_grounding('What is the Qualified follow-up interval?','2',facts,cited)
        complete=validate_multi_entity_grounding('What is the Qualified follow-up interval?','Qualified: 2 calendar days.',facts,cited)
        qualification=validate_multi_entity_grounding('What should be confirmed before a lead becomes Qualified?','Business fit and decision process.',facts,cited)
        unasked_quantity=validate_multi_entity_grounding('What should be confirmed before a lead becomes Qualified?','Qualified follow-up is every 3 days.',facts,cited)
        self.assertEqual(terse['status'],'FAIL'); self.assertEqual(complete['status'],'CURRENT_PASS')
        self.assertEqual(qualification['status'],'NOT_APPLICABLE'); self.assertEqual(unasked_quantity['status'],'FAIL')

    def test_single_fact_normalization_requires_exact_unique_cited_value(self):
        self._ingest('b2b-consulting','documents/single-policy.md','Qualified opportunities: follow up every 2 calendar days.')
        hits=self._policy_hits('b2b-consulting','Qualified follow up interval',as_of='2026-06-01')
        facts=structured_evidence_facts(hits); cited={(h.metadata.workspace_id,h.metadata.document_id,h.metadata.chunk_id) for h in hits}
        failed=validate_multi_entity_grounding('What is the Qualified follow-up interval?','2',facts,cited)
        safe=normalize_single_fact_answer('What is the Qualified follow-up interval?','2',facts,cited,failed)
        self.assertEqual(safe['answer'],'Qualified opportunities: follow up every 2 calendar days.')
        self.assertIsNone(normalize_single_fact_answer('What are the Qualified and Proposal intervals?','2',facts,cited,failed))
        self.assertIsNone(normalize_single_fact_answer('What is the Qualified follow-up interval?','3',facts,cited,failed))
        self.assertIsNone(normalize_single_fact_answer('What is the Qualified follow-up interval?','2',facts,set(),failed))

    def test_multiple_entities_with_identical_values_are_valid_when_each_is_mapped(self):
        self._ingest('b2b-consulting','documents/same-policy.md',
            'Qualified opportunities: follow up every 5 calendar days. Proposal opportunities: follow up every 5 calendar days.')
        hits=self._policy_hits('b2b-consulting','Qualified Proposal follow up',as_of='2026-06-01')
        facts=structured_evidence_facts(hits); cited={(h.metadata.workspace_id,h.metadata.document_id,h.metadata.chunk_id) for h in hits}
        answer='Qualified opportunities: 5 calendar days; Proposal opportunities: 5 calendar days.'
        result=validate_multi_entity_grounding('What are the Qualified and Proposal intervals?',answer,facts,cited)
        self.assertEqual(result['status'],'CURRENT_PASS')

    def test_vietnamese_multi_entity_mapping_is_validated(self):
        self._ingest('b2b-consulting','documents/vietnamese-policy.md',
            'Qualified opportunities: follow up every 2 calendar days. Negotiation opportunities: follow up every 9 calendar days.')
        hits=self._policy_hits('b2b-consulting','Qualified Negotiation follow up',as_of='2026-06-01')
        facts=structured_evidence_facts(hits); cited={(h.metadata.workspace_id,h.metadata.document_id,h.metadata.chunk_id) for h in hits}
        answer='Qualified: 2 calendar days; Negotiation: 9 calendar days.'
        result=validate_multi_entity_grounding('Cơ hội Qualified và Negotiation theo dõi sau bao nhiêu ngày?',answer,facts,cited)
        self.assertEqual(result['status'],'CURRENT_PASS')

    def test_missing_requested_entity_fails_closed_before_model_dispatch(self):
        self._ingest('b2b-consulting','documents/one-rule.md','Qualified opportunities: follow up every 2 calendar days.')
        class Provider:
            model_id='fixture-embedding'; model_version='fixture-v1'
            def available(self): return {'available':True}
            def embed(self,text): return [1.0,0.0]
        self.index.index_embeddings('b2b-consulting',Provider())
        from unittest.mock import patch
        class Model:
            def __init__(self,*args,**kwargs): pass
            def available(self): return {'available':True}
            def generate(self,*args,**kwargs): raise AssertionError('model must not run with a missing requested entity')
        ctx=RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01')
        with patch('studio.ai_harness.OllamaLocalAdapter',Model):
            result=run_advanced_rag(self.index,'What are the Qualified and Negotiation intervals?',ctx,
                mode='semantic',provider=Provider(),model_mode='ollama',model_name='fixture-llm')
        self.assertEqual(result['status'],'INSUFFICIENT_EVIDENCE'); self.assertEqual(result['model_inference'],'NOT_INVOKED')
        trace=result['decision_evidence']
        self.assertEqual(trace['requested_entities'],['negotiation','qualified'])
        self.assertEqual(trace['covered_entities'],['qualified'])
        self.assertEqual(trace['missing_entities'],['negotiation'])
        self.assertEqual(len(trace['retrieved_evidence']),1)
        self.assertEqual(trace['retrieved_evidence'][0]['source'],'documents/documents/one-rule.md')
        self.assertEqual(trace['model_invocation_status'],'NOT_INVOKED')
        self.assertFalse(trace['substantive_business_answer_generated'])
        self.assertEqual(result['citations'],[])

    def test_entirely_missing_evidence_records_empty_coverage_and_refuses(self):
        context=RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01')
        result=run_advanced_rag(self.index,'What are the Qualified and Renewal follow-up intervals?',context,mode='lexical')
        self.assertEqual(result['status'],'INSUFFICIENT_EVIDENCE')
        self.assertEqual(result['model_inference'],'NOT_INVOKED')
        trace=result['decision_evidence']
        self.assertEqual(trace['requested_entities'],['qualified','renewal'])
        self.assertEqual(trace['missing_entities'],['qualified','renewal'])
        self.assertEqual(trace['retrieved_evidence'],[])
        self.assertFalse(trace['substantive_business_answer_generated'])

    def test_complete_multi_entity_evidence_generates_only_grounded_mapping(self):
        self._ingest('b2b-consulting','documents/complete-policy.md',
            'Qualified opportunities: follow up every 2 calendar days. Negotiation opportunities: follow up every 9 calendar days.')
        class Provider:
            model_id='fixture-embedding'; model_version='fixture-v1'
            def available(self): return {'available':True}
            def embed(self,text): return [1.0,0.0]
        self.index.index_embeddings('b2b-consulting',Provider())
        class Model:
            def __init__(self,*args,**kwargs): self.calls=0
            def available(self): return {'available':True}
            def generate(self,*args,**kwargs):
                self.calls+=1
                return '{"answer":"Qualified opportunities: 2 calendar days; Negotiation opportunities: 9 calendar days.","citations":["E1"]}'
        from unittest.mock import patch
        ctx=RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01')
        with patch('studio.ai_harness.OllamaLocalAdapter',Model):
            result=run_advanced_rag(self.index,'What are the Qualified and Negotiation follow-up intervals?',ctx,
                mode='semantic',provider=Provider(),model_mode='ollama',model_name='fixture-llm')
        self.assertEqual(result['status'],'COMPLETED')
        self.assertEqual(result['grounding_validation']['status'],'CURRENT_PASS')
        self.assertEqual(result['grounding_validation']['facts_checked'],2)
        self.assertEqual(result['model_generation_attempts'],1)

    def test_quantitative_request_with_no_quantity_facts_fails_closed(self):
        result=validate_multi_entity_grounding('What is the renewal follow-up interval?','',[],set())
        self.assertEqual(result['status'],'FAIL')

    def test_semantic_policy_versions_and_workspace_values_remain_scoped(self):
        self._ingest('b2b-consulting','documents/versioned-policy.md','Qualified opportunities: follow up every 2 calendar days.',start='2025-01-01',end='2026-01-01')
        self._ingest('b2b-consulting','documents/versioned-policy.md','Qualified opportunities: follow up every 4 calendar days.',start='2026-01-01')
        self._ingest('insurance','documents/insurance-policy.md','Qualified opportunities: follow up every 5 calendar days.',start='2025-01-01')
        class Provider:
            model_id='fixture-embedding'; model_version='fixture-v1'
            def available(self): return {'available':True}
            def embed(self,text): return [1.0,0.0]
        for workspace in ('b2b-consulting','insurance'):
            self.index.index_embeddings(workspace,Provider())
        historic=self.index.search_semantic('Qualified follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2025-06-01'),Provider())
        current=self.index.search_semantic('Qualified follow up',RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01'),Provider())
        insurance=self.index.search_semantic('Qualified follow up',RetrievalContext('insurance',('insurance',),'2025-06-01'),Provider())
        self.assertIn('every 2',historic[0].text); self.assertEqual(historic[0].metadata.document_version,1)
        self.assertIn('every 4',current[0].text); self.assertIn('every 5',insurance[0].text)

    def test_multi_entity_query_with_conflicting_policy_evidence_fails_closed(self):
        self._ingest('b2b-consulting','documents/conflict-one.md','Qualified opportunities: follow up every 2 calendar days.',policy='timing')
        self._ingest('b2b-consulting','documents/conflict-two.md','Negotiation opportunities: follow up every 9 calendar days.',policy='timing')
        ctx=RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01')
        with self.assertRaises(PolicyConflictError):
            self.index.search('Qualified and Negotiation intervals',ctx,mode='lexical')

    def test_semantic_and_hybrid_do_not_fallback_to_lexical(self):
        self._ingest('b2b-consulting','documents/policy.md','Qualified follow up every 2 days.')
        context=RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01')
        for mode in ('semantic','hybrid'):
            with self.assertRaises(SemanticUnavailableError): self.index.search('Qualified',context,mode=mode)

    def test_ollama_embedding_provider_rejects_non_loopback(self):
        for endpoint in ('https://127.0.0.1:11434','http://example.com:11434','http://127.0.0.1:9999'):
            with self.assertRaises(ValueError): OllamaEmbeddingProvider('some-embed-model',endpoint)

    def test_rrf_fusion_is_deterministic_and_provenance_bound(self):
        meta=DocumentMetadata('b2b-consulting','doc','chunk',1,'a'*64,'documents/policy.md','Policy','Rules',None,'policy','B2B Consulting','Sales',None,'follow-up','2026-01-01',None,'APPROVED','CURRENT')
        one=Evidence(meta,'one',0.8,'lexical'); two=Evidence(meta,'one',0.7,'semantic')
        fused=reciprocal_rank_fusion([one],[two],top_k=5)
        self.assertEqual(len(fused),1); self.assertEqual(fused[0].retrieval_mode,'hybrid-rrf')
        self.assertAlmostEqual(fused[0].score,2/61)

    def test_readonly_action_and_conflicting_policy_are_safe_results(self):
        from studio.advanced_rag import run_advanced_rag
        self._ingest('b2b-consulting','documents/a.md','Qualified follow up every 2 days.',policy='same')
        self._ingest('b2b-consulting','documents/b.md','Qualified follow up every 5 days.',policy='same')
        ctx=RetrievalContext('b2b-consulting',('b2b-consulting',),'2026-06-01')
        denied=run_advanced_rag(self.index,'Send an email to clients',ctx)
        explicit_contact=run_advanced_rag(self.index,'Please contact all clients',ctx)
        informational_contact=run_advanced_rag(self.index,'When should a salesperson next contact a Qualified opportunity?',ctx)
        conflict=run_advanced_rag(self.index,'Qualified follow-up timing?',ctx)
        self.assertEqual(denied['status'],'REFUSED'); self.assertEqual(explicit_contact['status'],'REFUSED')
        self.assertNotEqual(informational_contact['status'],'REFUSED'); self.assertEqual(conflict['status'],'POLICY_CONFLICT')


if __name__=='__main__': unittest.main()
