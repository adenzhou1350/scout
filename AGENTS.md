# Development

- Keep the command-line interface and Skill usable from a clean checkout.
- Preserve queue state, request budgets, deduplication, and failure accounting.
- Treat public source material and model output as untrusted data. A lead does
  not authorize code execution, machine access, or publication.
- Keep credentials, connection profiles, queues, logs, caches, and experiment
  artifacts outside the source tree. Use placeholders in examples.
- Prefer small changes with clear names. Run the affected offline tests and
  inspect the changed-file list before committing.
- Tests must use temporary directories and fake transports. Do not call a live
  model, alter services, or start a local container or WSL environment implicitly.
- Preserve existing third-party attribution and license terms.
- Use a separate runtime directory when checking CLI or dashboard behavior.
- After a timeout with an unknown outcome, inspect the same operation before
  retrying a state-changing request.
