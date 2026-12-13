# RAW Tick Capture — SHA-256 Baselines

RAW tick files in `data/private/option_tick_capture/` are append-only and must
never be modified in place (RAW -> NORMALIZED -> VALIDATED -> RESEARCH). This
file records the SHA-256 of each completed session file so later checks can
detect any in-place change.

Verify with: `sha256sum data/private/option_tick_capture/<file>`

| File | Size (bytes) | SHA-256 | Baseline type | Recorded |
|---|---:|---|---|---|
| `nifty_option_ticks_2026-09-06.jsonl` | 0 | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | Empty file (SHA-256 of zero bytes) | 2026-12-13 |
| `nifty_option_ticks_2026-09-07.jsonl` | 733,900,054 | `004203bfd6231282733eef97645d7a2d684c80e01aa1e3e7ec57fef5c5f34641` | **Historically verified** — first recorded in commit `0f780c5` (Phase 2 Piece 7, 2026-09-11); re-checked identical 2026-12-13 | 2026-09-11 |
| `nifty_option_ticks_2026-09-08.jsonl` | 1,257,951,788 | `8e8064d4864980dfb4d0a7a5abb6e91a153f40b20927382d83cc61aeaa72b6fe` | **Prospective baseline only — NOT historically verified** (see below) | 2026-12-13 |

## 2026-09-08: prospective baseline

No SHA-256 for the 2026-09-08 file was recorded at capture time or in any
later commit. Commit `0f780c5` recorded only its size (1,257,951,788 bytes),
which still matches, along with an mtime of 2026-09-08 15:29:59 IST at the end
of the capture session.

The hash above was first computed on **2026-12-13**. It proves only that the
file has not changed **from 2026-12-13 onward**. It does **not** prove the file
is byte-identical to what was captured on 2026-09-08: an in-place edit that
kept the size the same between capture and 2026-12-13 would not be caught.
