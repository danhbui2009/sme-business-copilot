# Architecture

The workflow validates a request, retrieves relevant local document chunks, validates the synthetic business dataset, calculates deterministic measures, and builds an answer with citations and a calculation trace. Tool definitions are allowlisted as read-only. If retrieved evidence is insufficient, the answer path may abstain.

Core modules: `studio/copilot.py`, `studio/knowledge.py`, `studio/business_data.py`, `studio/ai_harness.py`, and `studio/answer_synthesis.py`. Synthetic data and policy packs are under `projects/sme-business-copilot/workspace/` and `industry-packs/`.
