# data_dictionary_explorer_and_audience_tools/audience_creators_report.py

Who is creating audiences, how, and what they are making, over the last 30
days (or `--days N`). The result is one HTML page that opens in any browser.
**Read-only**: it uses only GETs, to the audiences API and the Adobe user
directory.

## Run it

```text
python data_dictionary_explorer_and_audience_tools/audience_creators_report.py "<credential>" --sandbox prod
python data_dictionary_explorer_and_audience_tools/audience_creators_report.py "<credential>" --sandbox prod --days 14
```

It takes about 20 seconds. The page is written to the repo's gitignored
`output/` folder (or `AEP_OUTPUT_DIR`):
`Audience creators - <sandbox title> - <date>.html`. It names people, so keep
it out of shared folders.

## What the page shows

- **Headline numbers:** audiences created, people creating them, how many came
  from consultants, and the busiest person.
- **By person and method:** a bar per person, split by method. Click a person
  to see only their audiences.
- **Per day:** audiences created each day, split by method.
- **People:** email, account ID, count, methods, how the audiences are
  evaluated (batch, streaming or edge), the naming prefixes they use, how many
  are still published, and the date of their last one.
- **Every audience:** date, name and description, who made it, method,
  evaluation, state and profile count. You can search it and filter by method.

Methods come from the audience's origin:

| Origin | Shown as |
| --- | --- |
| `REAL_TIME_CUSTOMER_PROFILE` | Rules (Segment Builder) |
| `DATA_DISTILLER` | Data Distiller (SQL) |
| `CUSTOM_UPLOAD` | Upload / external |
| `AUDIENCE_ORCHESTRATION` | Audience Composition |
| `CUSTOMER_JOURNEY_ANALYTICS` | Customer Journey Analytics |
| `LOOK_ALIKE` | Look-alike |

## Marking consultants

The directory can't tell a consultant from staff: they all have the client's
email domain. You mark them in the client's block of the gitignored
`config.json`:

```json
"audience_creators": {
    "consultants": ["<email>", "<email>"],
    "consultant_account_pattern": "<regex on the account ID>"
}
```

You can also mark them for one run with `--consultants=a@x,b@y` or
`--consultant-pattern=REGEX`. Marked people get a "consultant" badge, and the
headline gives their share of the audiences.

## Limits

- **Deleted audiences:** the API lists only audiences that still exist. One
  made and deleted inside the period is not counted.
- **Names:** the user directory supplies them. Adobe's own services and API
  integrations are labelled as such.

Tests: `python -m unittest tests.test_audience_creators_report`.
