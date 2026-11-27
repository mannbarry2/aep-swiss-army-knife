# data_dictionary_explorer_and_audience_tools/audience_cleanup_tag_then_delete.py

Checks a clean-up list of audiences against everything live, then tags,
unpublishes and deletes in careful stages. **It writes to AEP only when given
`--tag`, `--unpublish`, `--republish` or `--delete`.** Without one of them it
only reads.

## The runs

```text
python data_dictionary_explorer_and_audience_tools/audience_cleanup_tag_then_delete.py "<credential>" --sandbox=prod --list="<list.xlsx>"
    read-only: a risk verdict for every audience on the list

... --tag                 tag every CLEAR audience (default tag DESTROY) for review in the UI
... --unpublish --limit=1 make one tagged CLEAR audience inactive; look at it
... --unpublish           make the rest inactive (audiences built on others go first)
... --republish           undo: put every unpublished audience back to its previous state
... --delete --limit=10   delete ten tagged CLEAR audiences, already unpublished, that nothing is built on
... --unblock             free parents Adobe will not unpublish: delete the listed children under them, then unpublish them
```

The list is an .xlsx with columns `Sandbox`, `Audience name` and `DELETE` (y).
Rows for another sandbox, or not marked y, are skipped.

## What counts as a risk

Every run re-reads everything first: all audiences (inactive ones too), every
AJO journey version, every destination dataflow. Only **live** journeys count:
Live/Deployed, and Closed (no new entrants, still running for those already in
it). Draft, stopped, finished and paused journeys do not block; they are listed
in their own column.

| Risk verdict | Why it matters |
| --- | --- |
| RISK - used by a LIVE journey | a running journey reads it, or names it in a condition step (`inAudience("name")`, found by searching the whole journey definition) |
| RISK - feeds a LIVE journey through another audience | an audience built on it, at any depth, is used by a live journey; the chain is written out |
| RISK - sent to a live destination | unpublishing stops an activation |
| RISK - other audiences are built on it | active audiences not on the list depend on it; Adobe refuses |
| RISK - built on by an audience at risk | an audience on the list that is built on it is blocked itself |
| CHECK - in a switched-off destination | still mapped |
| CLEAR - after the audiences built on it | everything built on it is on the list and clear; `--unpublish` does those first |
| CLEAR | nothing live uses it |

Each row has a **Question for whoever made the list**, so the risky rows can be
sent back as they are. Adobe itself does **not** check journeys before an
unpublish or delete, which is why this tool does.

## Safety

- If the audience list, the journeys or the destinations cannot all be read,
  every writer refuses to run.
- `--tag` keeps the audience's other tags and re-reads it afterwards to check.
- `--unpublish` only touches audiences that are tagged and CLEAR on that run's
  fresh checks; it writes each one's previous state to
  `output/audience_cleanup_unpublished_<sandbox>.jsonl` before changing it,
  and reads the state back afterwards. If an audience built on another fails,
  the one underneath is left alone.
- `--delete` only takes audiences already unpublished, requires nothing to be built on them, appends its
  full definition to `output/audience_cleanup_deleted_<sandbox>.jsonl` (the
  only way back), and confirms with a 404 afterwards.
- Adobe will not unpublish an audience while **any** audience is built on it,
  even an inactive one. `--unblock` deletes the listed, tagged, CLEAR,
  unpublished audiences at the bottom of a family, then unpublishes the one
  above, in rounds. A family that reaches any audience not on the list is
  left entirely alone; top parents are unpublished, not deleted.
- AJO campaigns are not checked (the API gives campaigns no audience id).

## Output

One workbook beside the list, overwritten each run:
`Audience clean-up - <sandbox title>.xlsx`. Times are UTC.
