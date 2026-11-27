# Data Dictionary Explorer: the usage log

The Explorer is one HTML file with no server behind it. To see who uses it and
how often, the page sends one small row per page viewed to an address you give
it when you build it. Something has to receive those rows: the steps below use
a Power Automate flow that adds each one to a SharePoint list.

Nothing is logged unless the page is built with that address. With it, the
page:

- asks each person once for their **name and team**, remembered on that
  computer (they can **Skip** and stay anonymous, and change it later from the
  link at the foot of every page);
- says at the foot of every page that use is recorded, and as whom;
- sends a row when the page is opened, for every page viewed, and for every
  search.

## What each row holds

| Field | Example |
| --- | --- |
| `when` | `2026-11-27T16:40:12.345Z` (UTC) |
| `name`, `team` | what the person typed; blank when they skipped |
| `anonymous` | `true` when they skipped |
| `event` | `open`, `view`, `search` or `identity changed` |
| `page` | `field`, `schema`, `dataset`, `audience`, `fields`, `search`, `home`, ... |
| `item` | the field path, schema, audience id or search words |
| `title` | the page's heading |
| `explorer`, `explorerVersion`, `workbook` | which Explorer (sandbox), its version and the workbook it was built from |
| `session` | a random id for one opening of the page, to count visits |

## 1. The list

Create a SharePoint list (for example *Explorer usage*) on a site the team can
read, with these columns. Use the built-in **Title** column for `title`.

| Column | Type |
| --- | --- |
| When | Date and time (include time) |
| Name | Single line of text |
| Team | Single line of text |
| Anonymous | Yes/No |
| Event | Single line of text |
| Page | Single line of text |
| Item | Multiple lines of text |
| Explorer | Single line of text |
| Explorer version | Single line of text |
| Workbook | Single line of text |
| Session | Single line of text |

## 2. The flow

1. In Power Automate, create an **Automated cloud flow** (or **Instant**, then
   pick the trigger) with the trigger **When an HTTP request is received**.
   This is a premium trigger: you need a licence that includes it.
2. In the trigger, set **Who can trigger the flow?** to **Anyone**. The page has
   no way to sign in, so it can only reach a trigger open to anyone with the
   address. The address carries a long signature; treat it like a password.
3. Add **Parse JSON**. Content: the trigger's **Body**. Schema: choose
   *Use sample payload to generate schema* and paste:

   ```json
   {"when": "2026-11-27T16:40:12.345Z", "name": "A Person", "team": "A Team", "anonymous": false,
    "event": "view", "page": "field", "item": "_x.y", "title": "Y", "explorer": "Sandbox",
    "explorerVersion": "0.10.0", "workbook": "Data Dictionary - Sandbox - 2026-11-27.xlsx", "session": "k3j9x0aa"}
   ```

   The page sends the row as plain text (so a browser opening a file from
   disk is allowed to send it at all); Parse JSON turns it back into fields.
4. Add SharePoint **Create item** on the list, and map each column to the
   Parse JSON output of the same name (`title` into Title).
5. Save. The trigger now shows its **HTTP POST URL**: copy it.

## 3. Build the Explorer with it

```text
python data_dictionary_explorer_and_audience_tools/data_dictionary_explorer_html_builder.py --sandbox=<sandbox> --client=<client> --usage-url="<the HTTP POST URL>"
```

or set `DD_USAGE_URL` once and leave the flag off. The address goes on the
command line or in the environment, never in the code or a commit.

Open the new page, type a name, click about, and check that rows arrive in the
list (the flow's run history shows each one).

## Reading it

The list is the log. Group or filter its views by Name, Explorer or Page; or
open it in Excel for a pivot of visits (distinct Session) per person per week,
and of the fields and audiences people look at most.
