# AGENTS.md

## Pull request titles

When opening or retitling a pull request, the title itself must start with a lowercase release-please conventional-commit prefix. Squash merges use the pull request title as the commit message.

Use `type: subject` or `type(scope): subject`. Put `!` before the colon for a breaking change (`feat!:`, `fix(scope)!:`).

The Python releaser in this repo accepts `feat`, `fix`, `perf`, `deps`, `revert`, `docs`, `style`, `chore`, `refactor`, `test`, `build`, and `ci`. `feat` is a minor bump. `fix`, `perf`, `deps`, `revert`, and `docs` are patch bumps. `style`, `chore`, `refactor`, `test`, `build`, and `ci` do not open a release unless the change is breaking. A breaking change is a major bump.
