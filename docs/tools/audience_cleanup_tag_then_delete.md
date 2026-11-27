# data_dictionary_explorer_and_audience_tools/audience_cleanup_tag_then_delete.py

Checks a clean-up list of audiences before anything is deleted, then tags and
deletes in careful stages. **It writes to AEP, but only when given `--tag` or
`--delete`.** Without either flag it only reads.

## The three runs

```text
python data_dictionary_explorer_and_audience_tools/audience_cleanup_tag_then_delete.py "<credential>" --sandbox=prod --list="<list.xlsx>"
    read-only: the workbook says, for every audience on the list, whether it is safe to delete

... --tag --limit=1     tag one safe audience (default tag DESTROY), look at it in the UI
... --tag               tag every safe audience, for a person to review in the UI
... --delete --limit=10 delete ten audiences that are safe AND already tagged
```

The list is an .xlsx with columns `Sandbox`, `Audience name` and `DELETE` (y).
Rows for another sandbox, or not marked y, are skipped.

## What counts as a risk

Every run re-reads everything first: all audiences (inactive ones too), every
AJO journey version, every destination dataflow. An audience is **blocked** when:

| Risk verdict | Why it matters |
|---|---|
| RISK - feeds a LIVE journey | a running journey reads it (Read Audience / Audience Qualification) |
| RISK - named in a LIVE journey | a running journey names it in a condition step, e.g. `inAudience("name")`. Found by searching the whole journey definition for the audience's id and name |
| RISK - sent to a live destination | deleting stops an activation |
| RISK - a draft or paused journey reads it | someone may still be building or holding that journey |
| RISK - named in a journey that has not ended | as above, from the text search |
| RISK - other audiences are built on it | audiences not on the list depend on it; Adobe refuses the delete |
| CHECK - in a switched-off destination | still mapped, so Adobe refuses the delete |
| WAIT - delete the audiences built on it first | everything built on it is on the list too; a later run frees it |

Stopped and Finished journeys do not block (they are listed in their own
column). Published audiences may be deleted; `--block-published` blocks them.
Adobe itself does **not** check journeys before a delete, which is why this
tool does.

Each row has a **Question for whoever made the list**, so the risky rows can be
sent back as they are.

## Safety

- If the audience list, the journeys or the destinations cannot all be read,
  `--tag` and `--delete` refuse to run.
- `--tag` keeps the audience's other tags and re-reads it afterwards to check.
- `--delete` only touches audiences that are tagged, on the list and safe on
  that run's fresh checks; it re-reads each one first, appends its full
  definition to `output/audience_cleanup_deleted_<sandbox>.jsonl` (the only
  way back), and confirms with a 404 afterwards.
- AJO campaigns are not checked (the API gives campaigns no audience id).

## Output

One workbook beside the list, overwritten each run:
`Audience clean-up - <sandbox title>.xlsx`. Times are UTC.
