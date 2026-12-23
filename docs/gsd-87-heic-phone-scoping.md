# GSD-87 — HEIC/phone pipeline, advanced retouching (scoping notes)

**State:** blocked on a scope decision. Nothing built yet.

## What the ticket says

One line in PLAN.md ("Out of scope (lean v1)"): *HEIC/phone pipeline,
advanced retouching*. That is two unrelated jobs, and the plan says it stays
in the backlog until JD gives it a shape. The 2026-12-17 triage comment says
the same thing: reframe into a scoped issue before work starts.

## What the code does today

- Import only takes Fuji raw files. `import_card.py:17` matches `.raf`
  only, and `list_source_rafs()` is the entry filter, so a phone folder
  never becomes a session.
- Proof and grade go through RawTherapee (`engines/rawtherapee.py`), which
  does not open HEIC. There is no HEIC decode path anywhere in `src/`.
- Thumbnails and print/web export already fall back to ImageMagick or
  macOS `sips` (`thumbs.py:180-185`, `export.py:18`). Both can read HEIC.
- The library side already knows about HEIC files. `catalog.py:312-313`
  gives them their own `heic` class, the audit grid filters on `heic`
  (`web.py:459`), and the NAS inventory counted about 13.5k HEIC files.
  So they are visible in the catalog but cannot be developed.
- "Advanced retouching" has no home in the repo at all. The only edit
  engine is a global PP3 profile; there is no healing, cloning or local
  adjustment support.

## The decision JD needs to make

Pick one, and say which half of the title it covers:

1. **Phone intake only.** Take HEIC/JPG from a phone folder into a normal
   session, make proofs via sips or ImageMagick, export web + print. No
   new look engine, no colour stock. Cheapest path to real value: the
   13.5k NAS HEICs become viewable and exportable.
2. **Phone intake plus a phone grade.** As above, but add a grade step
   for non-RAF files. Sets a new look question (do phone shots get ACROS
   or stay colour?) and needs a second engine beside RawTherapee.
3. **Retouching only.** A local-edit workflow on existing RAF sessions.
   This is a separate project, not an extension of the phone pipeline.

## Open questions

- Do phone files get the ACROS look, or stay colour?
- Do HEIC files stay where they are on the NAS and get imported in place,
  or get converted to JPEG once and then treated like normal JPGs?
- Is retouching its own ticket, split off from this one?

## Cost guess

Option 1 looks like a day: extend the import filter, add a decode helper,
test on a small phone folder. Options 2 and 3 are bigger and need a look
decision first.

## Work done so far

This file only. No code changes.
