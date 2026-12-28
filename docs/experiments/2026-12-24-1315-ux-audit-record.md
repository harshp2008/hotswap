# Outside UX audit of the command line (2026-12-24)

Findings: [../ux-audit-2026-12-24.md](../ux-audit-2026-12-24.md). Documentation only; no code changed.

| Item | Value |
| --- | --- |
| When (IST) | 2026-12-24, about 13:15 to 13:25 |
| Machine | HP 15-fd1xxx, Intel Core Ultra 7 155H (22 threads), 24 GB RAM, Ubuntu 24.04.5, kernel 7.0.0-56-generic |
| Repo / branch / base | hotswap, `docs/ux-audit-2026-12-24`, from `main` `aafbefd` |
| Result | 2 broken, 7 confusing, 1 ugly, 4 polish |

Done: the command line run by hand against test folders in a temporary directory. The real `/mnt/hotswap` area, the
real Drive and any installed daemon were not touched.

Not run: the test suite, anything needing root (`setup-area`), a real offload or restore.

Choice: work kept on its own branch. Undo: close the pull request and delete the branch.

Bugs open: B1 and B2 and C1 to C7 in the findings. To do next: the backend items (C3, C6, C7), then the wording.
