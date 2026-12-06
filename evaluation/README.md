# evaluation

Agent evaluation: scenarios and ground truth, evaluation harness, baselines (Adtributor, naive LLM), ablation configurations and published results.

- [`scenarios/`](scenarios/README.md): ten types of anomaly with a known cause, their templates and schema, and how to draw and inject them.
- `ground_truth/<run_id>/`: what an investigation should find for each injected scenario (generated).
