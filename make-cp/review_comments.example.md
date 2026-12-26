# Review on Checkpoint cp-260315

## General Comments - Round 1 [DONE]

- Rename the `sync` command to `pull`, since it never uploads anything. Update the docs and tests to match.
- `src/utils.rs` holds unrelated things. Split it and name each file by what it does.
- Is the `--legacy` flag still used? If not, delete it.

## General Comments - Round 2

- Tests should not call private helpers. Fix this everywhere, not only in `tests/pull.rs`.
- Why is the cache under the config folder and not under the cache folder?

## Comments on Needs Your Check

- C1. Ran the steps on macOS. The window stays open, so this is a real bug.
- C2. Works as expected.

## Comments on Problems Found

- F1. As recommended.
- F2. (b), but keep the old config key name.
- F3. Leave it for now and add it to the plan in `x_plan.md`.

## Comments on Minor Problems

Approve all, except:

- Skip M3. The duplicate is on purpose.
- M7: delete the comment instead of rewriting it.

## Comments on Where to Look - 1

Do as you suggested.

## Comments on Where to Look - 2

- I prefer (a). Write the protocol down in `docs/protocol.md` before changing any code.

## Comments on Where to Look - 3
