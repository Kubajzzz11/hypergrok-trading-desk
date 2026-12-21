"""Stage 1 offline research engine, planned design in docs/STAGE1_DECISIONS.md.

This package currently contains the DSL v1 parser and validator (`backtest.dsl`), the pure
expression evaluator (`backtest.evaluator`) and the offline verified dataset loader
(`backtest.dataset`). It has no simulator or reports. No module here makes a network call or
starts a process; only `backtest.dataset` reads files, and only through `dataset_core`.
"""
