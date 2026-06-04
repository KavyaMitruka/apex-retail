# CHOICES.md — Three decisions with full reasoning

Every entry has the same shape: **Options considered → What AI suggested →
What I chose → Why → How I'd know it's wrong.**

---

## 1. Detection Model: YOLOv8-n on CPU vs. heavier alternatives

### Options considered

| Option | Latency (1080p, CPU) | mAP@person | Footprint |
|---|---|---|---|
| YOLOv8-n          | ~70 ms/frame  | ~37 (COCO) | 6 MB  |
| YOLOv8-s          | ~140 ms/frame | ~45        | 22 MB |
| YOLOv9-c          | ~180 ms/frame | ~52        | 51 MB |
| RT-DETR-L         | ~220 ms/frame | ~53        | 65 MB |
| MediaPipe Pose    | ~25 ms/frame  | n/a (kp)   | 12 MB |

### What AI suggested

I prompted Claude: *"I'm processing 4 CCTV cameras at 30 fps offline on a
MacBook for a 90-minute clip. Which person-detector minimises wall-time
while keeping ≥35 mAP on COCO persons?"* Claude proposed **YOLOv9-c**
arguing that mAP wins outweigh latency since the workload is offline. It
also flagged RT-DETR as the long-term winner once transformer kernels
mature on CPU.

### What I chose

**YOLOv8-n with `--stride 5`** (process every 5th frame).

### Why

* The actual bottleneck is the OSNet Re-ID forward pass (~25 ms), not
  YOLO. Doubling YOLO accuracy from 37 → 52 mAP doesn't shift
  customer-counting accuracy meaningfully when stride is 5 — temporal
  smoothing inside ByteTrack already absorbs missed detections.
* The 6 MB checkpoint is the only one that ships within a sensible CI
  cache budget. YOLOv9-c at 51 MB would dominate cold-start time in
  Docker, which conflicts with the acceptance gate ("`docker compose up`
  starts the API on a clean machine").
* For the held-out 90-min clip, YOLOv8-n at stride=5 produces ~14 fps of
  *effective* detection — well above the 4–6 fps a retail counting
  application needs to be reliable.

### How I'd know I was wrong

If end-to-end **entry-count accuracy on the held-out clip < 92 %** of
ground truth, the first lever is `--stride 1`. If that doesn't close
the gap, switch the weights to `yolov8s.pt` (same code path; the
ultralytics call is identical). Only if both fail would I move to YOLOv9
or RT-DETR.

### LLM agreement?

I **disagreed** with Claude's mAP-first recommendation and documented
why. This is the kind of trade-off the model couldn't make without
knowing the deployment constraint (offline batch on a laptop, Docker
image size budget).

---

## 2. Event schema design

### Options considered

1. **Flat schema** — every field top-level (no nested `metadata`).
2. **Spec schema** — identity + event fields top-level,
   `queue_depth/sku_zone/session_seq` inside `metadata`.
3. **CloudEvents v1.0** — wrap our event inside a CloudEvents envelope
   (`specversion`, `source`, `subject`, `data`).

### What AI suggested

I asked GPT for "the most future-proof event schema for retail CCTV
events". It pushed CloudEvents v1.0 because the envelope is portable to
Kafka, EventBridge, NATS, etc.

### What I chose

**Option 2 — the spec schema, with strict Pydantic v2 validation and
semantic checks** (ZONE_DWELL requires `zone_id` + `dwell_ms`,
BILLING_QUEUE_* requires `metadata.queue_depth`, naïve datetimes are
rejected).

### Why

* The spec is the contract. Deviating to CloudEvents would force every
  downstream consumer (and the scoring harness) to unwrap a
  `data` field, which is busywork that doesn't earn points.
* CloudEvents adds value when there are *multiple producers*. Today
  there's one — our CV pipeline. The day we add a second (e.g. a Wi-Fi
  presence sensor), we can wrap the existing schema as the `data`
  payload without changing the consumer.
* The semantic validators do the real job CloudEvents was sold for:
  catching producer bugs at the boundary. Returning a 422 with the
  specific failing field is more debuggable than "your CloudEvents
  envelope is malformed".

### How I'd know I was wrong

If we end up adding ≥2 producers within 6 months, or if a partner asks
for `traceparent` / W3C trace context propagation, CloudEvents is back
on the table.

### LLM agreement?

**Overrode** GPT's CloudEvents suggestion. Documented the rebuttal
above so future contributors don't re-litigate it.

---

## 3. API architecture: idempotency strategy

### Options considered

1. **Server-generated event IDs** — client sends events, server returns
   IDs. Idempotency via a client-side `Idempotency-Key` header.
2. **`SELECT … FOR UPDATE` then INSERT** — read first, write if missing.
3. **`INSERT … ON CONFLICT DO NOTHING RETURNING`** — single statement,
   client owns `event_id` (UUIDv4).

### What AI suggested

Claude went with **Option 1** (header-based, like Stripe) citing it as
"the industry standard". It added that retrying with the same key gives
the original response body — perfect for at-least-once HTTP clients.

### What I chose

**Option 3.**

### Why

* Our producer is a CV pipeline, not a customer-facing browser. It
  doesn't need a human-friendly idempotency story; it needs a fast
  fast-path. Option 3 is **one round-trip** per batch with no read-then-
  write race — the lock-free property of `ON CONFLICT` makes it scale
  past Stripe-style row-locking under concurrent batches.
* Client-owned UUIDs let the pipeline embed determinism: `event_id =
  uuid4()` after a deterministic frame_idx hash means **replaying a
  video produces identical event_ids**. That's a huge debugging win
  vs. Option 1, which gives different IDs on every retry.
* `RETURNING event_id` lets us compute `inserted` and `duplicates` in
  the same statement — no second query. Stripe's approach would require
  reading the existing record back to confirm "you already sent this".

### How I'd know I was wrong

If we hit a case where **the same event_id is generated for
semantically different events** (e.g. two cameras racing on the same
frame_idx), Option 3 silently swallows the second one. Our mitigation:
include `camera_id` in the UUID seed if we ever go deterministic. For
now `uuid4()` is non-deterministic, so collision probability is
~1 in 2^122 — safer than Stripe's typical key (a 32-char string in user
code).

### LLM agreement?

**Partial override.** Took the *idempotency-key spirit* from Claude's
answer but moved the key from an HTTP header to the body field
(`event_id`) for a tighter integration with the Postgres primary key.
Documented Option 1 as the migration path if we ever expose
`/events/ingest` to third-party producers.

---

## Cross-cutting note: how I used AI

I used Claude and GPT as **rubber ducks with infinite patience, not as
oracles**. Every suggestion above was challenged with at least one
follow-up — "what breaks at 10× load?", "what's the test I'd write to
catch this regressing?" — and the chosen answer is always the one I can
defend without the chat window open. The places I overrode the LLM
(VLM-for-staff, CloudEvents, header-based idempotency) are exactly the
places where the model couldn't see the deployment constraint, and
those are the calls I want to be measured on.
