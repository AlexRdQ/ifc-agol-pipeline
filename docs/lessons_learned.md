# Lessons learned running an IFC → ArcGIS Online pipeline in production

Notes from operating this pipeline nightly on a large infrastructure project (~1,900 IFC models,
81 GB, dozens of design teams, 40 scene layers on ArcGIS Online). Every number below was measured on
the production machine; the method is in [performance_plan.md](performance_plan.md).

## 1. Measure before optimising: the slow part was not the geometry

The first full run took **19 h 22 min** for 1,575 IFCs. The intuition was "big models are slow".
The log said otherwise: every IFC took **~12 minutes regardless of size**. A 50 KB file took 681 s, a
200 MB file 1,121 s. Throughput was a flat 82 IFCs/hour for 19 hours.

Profiling a single IFC showed why: `BIMFileToGeodatabase` creates one feature class per IFC category
(57), of which 55 are empty, and every operation that creates or deletes a FileGDB object costs 2–3 s.
Post-processing spent 175 s deleting empty feature classes one by one and 77 s counting rows. While 19
workers ran, CPU was at 62 % and the antivirus alone used the equivalent of nine logical cores; disk
and network were idle.

**Lesson:** time per item vs item size is the cheapest profiler there is. A flat line means fixed
overhead per item, and no amount of parallelism or faster geometry will fix it.

## 2. In a FileGDB, the fastest delete is the one you don't do

Batching helped but not as much as expected: one `Delete` call with 56 feature classes still took
77 s, because the cost is per object, not per call. Counting rows with cursors cost another 27 s.

What worked:

- **Don't delete what you can ignore.** Empty categories stay in the cache; a small JSON file next to
  it lists the feature classes worth merging. Cost: 0 s.
- **Read metadata, don't open tables.** GDAL (which ships with ArcGIS Pro) reads the row counts of
  every table from the FileGDB headers in **0.09 s** for the whole database.
Result on six real IFCs (0.5–173 MB), same machine, old and new code back to back:
post-processing **160 s → 31 s** per IFC, geoprocessing calls **140 → 14**, total per IFC
**331 s → 199 s**, with identical feature classes and row counts.

- **One call per object, not per field or per condition.** `AddFields` + `CalculateFields` instead of
  4 × `AddField` + 4 × `CalculateField`; all denylist conditions in one selection; one `Merge` or one
  `Append` per group instead of copy → add field → calculate → append for every source.

## 2b. Then the fixed cost moved to the black box, so feed it more per call

After that, `BIMFileToGeodatabase` was 85 % of the time, and the flat line was back: **164 s for a
0.5 MB IFC, 198 s for a 173 MB one**. ~145 s of every call is overhead, not conversion. The tool
accepts a list of files and writes the source document of every row to `DocName`, so:

| | one call per IFC | one call for all |
|---|---|---|
| 4 IFCs (0.5–12 MB) | 629 s | **182 s** |
| 7 IFCs (0.5–173 MB, 310 MB) | 1,174 s | **334 s** |
| full worker (conversion + post-processing), per IFC | 199 s | **60 s** |

The pipeline now converts the changed IFCs of a group together, post-processes the result once and
stamps each row with its IFC name from `DocName`. Rows and columns per IFC are identical to converting
them one by one. Cumulatively, a worker does in 60 s what took 331 s per IFC at the start.

**Lesson:** when a vendor tool dominates and you can't change it, measure its cost against its input
size. A flat line means the overhead is per call, and the cure is fewer calls, not faster calls.

## 3. O(n × m) hides in API code

Publishing a group means finding every web map and web scene that uses the old layer. The code
downloaded the JSON of every web item **for every group**. Verification did the same and then called
`content.get` once per item and once per matching layer. Result: ~12–13 minutes of verification after
every run, even after runs that published nothing.

A run-wide index (each web item downloaded once, eight in parallel) brought verification from
**733–821 s to 19 s** with the same results, and it is skipped entirely when nothing was published.

Rewriting it also exposed one more silent failure: the "layer titled X points at the wrong item"
check had always crashed on a web map whose layer `title` was an object instead of text, and the
caller swallowed the exception and reported zero mismatches. The check had never actually run.

## 4. Silent failures cost more than crashes

The most expensive bugs never raised an exception:

- A rules-file path pointed one folder too high. The code logged "no denylist rules" and carried on:
  a 19-hour run produced unfiltered models, and fixing it required another 19-hour run.
- A YAML typo (`max_wrokers`) or a misplaced option was simply ignored. Four sharing options were
  never read at all, so the YAML said one thing and the pipeline did another.
- A configured "multipatch simplification" never ran: the tool does not exist in ArcGIS Pro 3.x and
  the code skipped it quietly.
- One column (`DocName`) survived attribute pruning because of a regex detail, producing ~1,600
  warnings per run that everybody had learned to ignore.

Fix: a strict configuration loader (unknown keys are errors, obsolete ones are reported), fail-fast
on missing inputs, and tests for each of these regressions.

## 4b. Then a bridge span looked empty, and four silent bugs were stacked behind it

A user noticed that the main span of a suspension bridge had no deck, girder or cables in the 3D
viewer. Nothing had failed: every run had ended "ok". Peeling it back took four fixes, each one
hidden by the previous:

- **Half the model was 5,500 km away.** `BIMFileToGeodatabase` reads the IFC's coordinate system from
  a `.prj` file beside it. When the inputs moved to content-addressed folders (`by_sha/ab/<hash>.ifc`),
  the `.prj` stayed in the old root. Without it the conversion keeps local coordinates, labels them
  UTM, and the elements land near the equator: 283 of 1,570 IFCs, **187,791 of 385,214 elements**.
  Nobody saw them missing because nobody looks at the equator. Fix: every batch is converted from a
  local copy with the `.prj` beside it, and a conversion outside the project extent fails.
- **`Merge` dropped rows without failing.** The same IFC property was a number in some models and a
  GUID string in others. `Merge` takes the first source's field type and drops every row that does
  not fit, with a warning nobody reads (`WARNING 001156`): 18,436 of 43,962 rows of one layer,
  including the whole steel box girder. Fix: fields with mixed types become text, and every Merge /
  Append compares rows in with rows out and fails on a mismatch.
- **Two publishes overwrote each other.** Publishing runs three layers in parallel; two of them
  re-pointed the same web scene (read JSON, replace ids, write back) at the same moment, and the
  second write erased the first. Fix: scene read-modify-writes are serialised, with a test that
  reproduces the race.
- **Reconverting did not republish.** A group was rebuilt only when its files' hashes changed; files
  that were reconverted with the right `.prj` had not changed. Fix: a conversion in the run marks
  its group for rebuild.

**Lesson:** "the run succeeded" is not evidence. Check the output: rows in vs rows out, where the
features are, what each web scene points at. All three checks are now part of every run.

## 5. The pipeline was fine; the environment was not

Over three months, the runs that did not happen failed for reasons outside the code:

| Cause | How long until someone noticed |
|---|---|
| Scheduled task set to "run only when user is logged on"; Windows Update rebooted the machine | a week |
| The workstation hard-froze at idle (no blue screen, no dump), several times | 1–3 days each time |
| The stored credential for the IFC network share expired | 2 days |
| A 90-day ArcGIS Pro licence authorisation expired | 5 days |

None of these is a bug you can fix in Python. What you can fix is **the silence**: the scheduler
wrapper now checks every prerequisite before starting (interpreter, disk, packages, settings, input
share, licence, portal), retries what is transient, fixes what it can, and e-mails a diagnosis with the
exact command to run when it cannot. A run whose previous success is too old says so, which turns
"the server was frozen all weekend" into an e-mail on Monday morning instead of a question weeks later.

**Lesson:** for unattended jobs, alert on *absence* (no success in N days) and on *preconditions*, not
only on exceptions.

## 6. Make the project-specific parts data

The first version parsed file names with `name.split("_")[4]`. Every project names its models
differently, so the convention is now configuration: a regex with named groups (or token positions),
a group template (`"{discipline}_{designer}"`, `"{parent}"`, `"{stem}"`…), attribute patterns,
denylist rules, titles, folders and recipients. The code has no paths or names of its own, which is
what made it possible to publish it.

## 7. Blue/green for GIS layers

Replacing a hosted scene layer in place breaks every web scene that uses it if anything goes wrong.
Publishing a new layer, swapping the references in the dependent web maps/scenes, and only then
retiring the old one, with snapshots to roll back, made publication boring, which is the goal.
