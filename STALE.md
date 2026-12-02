# Deferred cleanup

Intentional technical debt: temporary implementations and limits kept on
purpose. Each entry says why it exists and when it can go.

## KISS lab bridge refuses extended (modulo-128) AX.25 setup

- **What:** `ScopedKiss.dispatch` in `src/federated_cms/kiss_lab.py` answers
  SABME with DM, so clients fall back to SABM (modulo 8).
- **Why it still exists:** the TCP KISS path decodes I and S frames as
  modulo 8 only. Accepting SABME would mis-read sequence numbers.
- **Remove when:** kissterm's frame decoder handles modulo-128 I and S frames
  and the bridge passes a modulo-128 session test.
- **Added:** 2026-11-25, PR #15.

## Raw QTH mail outlives the 90-day position retention

- **What:** inbound `QTH` messages in `shared_lab_mailbox_messages`
  (`direction = 'in'`), written by `LabMailboxService.store_message` in
  `src/federated_cms/lab_mailbox.py`; the position retention is in
  `src/federated_cms/robot.py` (`POSITION_RETENTION`, `prune_positions`),
  specified in `docs/INQUIRY-ROBOT-SLICE2.md`.
- **Why it still exists:** slice 2 deletes `robot_positions` rows after 90
  days, but the raw message holding the same coordinates is kept until the
  robot janitor exists (slice 7 of `docs/INQUIRY-ROBOT.md`). Pruning also
  runs only while a `Robot` runs.
- **Remove when:** the slice 7 janitor deletes the raw bytes of `QTH`
  messages no later than 90 days after `robot_inbox.received_at`, with a
  test that checks it.
- **Added:** 2026-12-02, branch `feat/robot-slice2` (slice 2 contract).
