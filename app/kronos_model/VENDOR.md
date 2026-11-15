# Vendored Kronos

Source: https://github.com/shiyu-coder/Kronos, commit 67b630e, folder `model/`.
Licence: MIT, see `LICENSE` in this folder. Copyright (c) 2025 ShiYu.

Changes:
- Relative import of `module` instead of editing `sys.path`.
- `auto_regressive_inference` takes `keep_samples=True` to return every sampled path
  instead of only their mean, so the journal can show how much the paths agree.

This folder is the only part of the repository not covered by the project's
own copyright notice.
