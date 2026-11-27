# Data Dictionary Explorer: the usage log

The Explorer is one HTML file with no server behind it. To see who uses it and
how often, the page posts a short card to a Teams channel each time someone
opens it, for example:

> **Jane Smith** (Marketing) opened the **Acme UK Prod** Data Dictionary Explorer
> 27 Nov 2026, 16:52 · Explorer v0.10.1 · Data Dictionary - Acme UK Prod - 2026-11-27.xlsx

Nothing is logged unless the page is built with a webhook address. With it,
the page:

- asks each person once for their **name and team**, remembered on that
  computer; they can **Skip** and show as "An anonymous person" (so does closing the page without answering), and change it
  later from the link at the foot of every page;
- says at the foot of every page that opening it is recorded, and as whom;
- posts one card per **opening** (not per page viewed, so the channel stays
  readable).

## Set up (two minutes, in Teams)

1. Make a channel for it. A **private** channel keeps the names to the people
   you add.
2. On that channel: **⋯ → Workflows**. Search **webhook** and choose
   **Send webhook alerts from anyone to Teams** (not "from people in your
   org": a page opened from a PC cannot sign in). Pick the team and channel,
   then **Save**.
3. Copy the link it shows. It carries a long signature: treat it like a
   password.

## Build the Explorer with it

Any of, first one wins:

- `--usage-url="<the link>"` on the command line;
- the `DD_USAGE_URL` environment variable;
- `"usage_url": "<the link>"` in the client's block of `config.json`
  (gitignored), so every build for that client has it.

The link never goes in the code or a commit.

## How it works

The page sends the card as JSON with `fetch` (`mode: "cors"`); the Workflows
endpoint allows any origin, including a page opened from disk (`Origin: null`).
It refuses `text/plain`, so a no-cors beacon does not work. Nothing is sent
during the page's `?selftest`.
