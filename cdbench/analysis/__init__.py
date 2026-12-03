"""Analysis layer for codedocs-bench: loading episode records, statistics, scoring and reports.

Standard library only. ``matplotlib`` is used for charts when it is installed and skipped otherwise.

Entry points:

- :func:`cdbench.analysis.load.load_runs` reads ``runs/<experiment>/episodes/*/record.json``.
- :func:`cdbench.analysis.report.build_report` computes every number; ``write_report`` renders it.
- :func:`cdbench.analysis.cli.register` adds ``report``, ``admit``, ``power`` and ``compare`` to a CLI.

The metric definitions live in ``docs/METRICS.md``.
"""

ANALYSIS_VERSION = "0.1.0"
