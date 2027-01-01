"""Research swarms (epic PER-384; PER-390: the engine).

A swarm is a group of Claude worker runs with one goal and shared caps, started by one
decision (``start_swarm`` or ``/swarm``) and run without asking the owner anything:

- ``engine.py``: ``SwarmEngine``, the loop runner that owns a swarm's lifecycle (start,
  tick, cancel, the hooks ``ClaudeRunner`` calls for its members).
- ``caps.py``: which cap a swarm hit, its remaining time, and member slot admission.
- ``args.py``: the caps as people write them (``4h``, ``400M``, ``08:00``).
- ``autonomy.py``: what a member's ``resonant ask|check|request`` get instead of the owner.
- ``prompts.py``: the members' prompts and the swarm's start and end lines.
- ``planner.py``: the lead model's one-shot that splits the goal into angles.
- ``archs/``: one module per architecture (only ``independent`` so far).

This package imports nothing from ``resonant.runners`` at module level except in
``engine.py`` (the runner imports ``autonomy``), so the runner and the desk can use it.
"""
