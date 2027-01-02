# Code Comments Rule

Do not write comments in code.

## Requirements

- **No explanatory comments**: Do not add inline comments, block comments, section-header comments, TODO/FIXME notes, or narration docstrings/JSDoc comments when writing or editing code.
- **Let code speak for itself**: Communicate intent through clear structure, straightforward control flow, and descriptive names for files, functions, classes, types, and variables.
- **Read the actual code**: When debugging, refactoring, or adding features, read and understand the real implementation and logic directly—never treat comments as a shortcut or source of truth.
- **No escape hatches**: Do not add comments to justify workarounds, summarize changes, or restate what code does. If logic feels unclear without a comment, simplify or rename the code instead.
- **Tooling-only exception**: The only permitted comment syntax is a machine-parsed directive strictly required by the runtime or toolchain (e.g., a file shebang `#!/usr/bin/env ...` or a mandatory compiler/type-checker directive when the code itself cannot satisfy the check). Never use comments to explain code to humans or future agents.
