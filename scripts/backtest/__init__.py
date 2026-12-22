"""Stage 1 offline research engine, planned design in docs/STAGE1_DECISIONS.md.

This package currently contains the DSL v1 parser and validator (`backtest.dsl`), the pure
expression evaluator (`backtest.evaluator`) and the offline verified dataset loader
(`backtest.dataset`), and the deterministic offline execution engine (`backtest.engine`, docs/STAGE1_DECISIONS.md
section 11). The engine returns an in-memory result and places no order. `backtest.runstore` durably stores and verifies one
run as a canonical JSON file (section 11.10). No module here makes a network call or
starts a process; `backtest.dataset` reads bundle files through `dataset_core`, and `backtest.engine` reads only its own source
files to record their hash, and `backtest.runstore` only creates, reads and unlinks files in a directory the caller names.
"""
