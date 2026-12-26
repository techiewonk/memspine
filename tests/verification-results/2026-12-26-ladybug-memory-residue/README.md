# LadybugDB writes leftover process memory into its file (RM-223)

LadybugDB 0.22.3, Windows, CPython 3.13, 2026-12-26. `python probe.py on` and `python probe.py off`, 25 s each.

| Run | Databases | Files holding the marker | Copies |
|---|---|---|---|
| Marker written to freed process memory, never given to the database | 149 | 28 | 6,543 (pages 0, 28, 29) |
| Control, no marker | 158 | 0 | 0 |

Found because `test_adr095_erasure_gate.py::test_graph_projection[True-ladybug]` failed once in the full run
(`{'m.db.ladybug': ['vrbnik']}`). The word is not in the live graph before or after the erase. The failing file was
not kept, so that this mechanism caused that one failure is inferred, not shown. The same test passed 15 repeats,
and 72 repeats of the same steps in four long-running processes left nothing.
