# Overhaul progress

Resume protocol: read this file, `docs/DECISIONS.md` and `git log --oneline` before doing anything else.

| Phase | Status | Notes |
|---|---|---|
| 0. Recon & baseline | done | old forge tests don't compile (10 arg-count errors); subgraphs 301; backrun import fails; old web build OK |
| 1. Skeleton & tooling | in progress | dead code/binaries/docs removed; OZ v5.7.0, forge-std v1.18.0; uv + pyproject |
| 2. Contract | in progress | ArbExecutor + SimFlashLender + TestToken; 15 forge tests incl. 512-run fuzz + attacks; fork tests pending |
| 3. Bot core | todo | |
| 4. Sim harness & hermetic E2E (scenarios 1–8) | todo | |
| 5. Fork & paper | todo | |
| 6. API & dashboard (scenario 9) | todo | |
| 7. Mutation checks | todo | |
| 8. Docs | todo | |
| 9. CI | todo | |
| 10. Final verification & report | todo | |
